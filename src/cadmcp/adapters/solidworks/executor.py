"""SolidWorks 执行器：逐条执行 NativeOp（pywin32 COM）。

逐步通过 SolidWorks 2024 SP05 实机验证；操作日志保留每一步的原生结果：
  - 每个 op 记录 ok/失败/耗时/异常，写入 <out_dir>/<name>.oplog.json
  - 关键 op 失败即停止并报告；非关键 op（装饰螺纹、倒角等）失败记为警告继续
  - 枚举常量按名字从 SW 常量类型库读取，不硬编码数值
  - 不依赖英文基准面名称（中文版为"前视基准面"），按特征树顺序取前三个基准面
单位：计划中为 mm/deg，这里换算为 SW API 的 m/rad。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import shutil
import tempfile
import time
import traceback
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from typing import Any
from xml.etree import ElementTree

from ...annotation_refs import annotation_reference_report, roughness_um
from ...detailing import VIEW_AXES, check_through_hole_callouts
from ...drawing_quality import (ASSEMBLY_FRAME_LEFT, OVERALL_BINDINGS, OVERALL_REFS, SHEET_METAL_DIMENSION_BINDINGS,
                                is_flat_dimension, verify_saved_face_notes)
from ... import platform_files, thumbnails
from ...ir.assembly_resolve import plane_mate_rows
from ...ir.contact_mates import contact_mates
from ...ir.drawing import sheet_template_key
from ...materials import MATERIALS
from ...pdf_delivery import (HoleNotePrintError, ShaftBoreDepthPrintError, TitleMetadataPrintError,
                             drawing_sheet_sizes, drawing_view_with_native_outline, has_pdf_signature,
                             inspect_drawing_pdf, inspect_native_drawing_pdf,
                             verify_balloon_frame_print, verify_bom_print, verify_hole_note_print, verify_pocket_floor_finish_print,
                             verify_shaft_bore_depth_print, verify_technical_note_print,
                             verify_title_metadata_print, verify_title_treatment_print)
from ..native import NativeOp

MM = 0.001
PDF_SAVE_AS_PRINTER_ERRORS = 0x1 | 0x1000  # swGenericSaveError | swFileSaveAsNotSupported
TRAY_PITCH_DIMENSION = "CADMCP_TRAY_PITCH_DIMENSION"
BROKEN_TUBE_PRINT_PLAN = "CADMCP_BrokenTubePrintV1"
TUBE_ROWS = "CADMCP_TubeRows"
SW_ZH_CN_VIEWS = {"*Front": "*前视", "*Back": "*后视", "*Left": "*左视", "*Right": "*右视",
                  "*Top": "*上视", "*Bottom": "*下视", "*Isometric": "*等轴测"}
SW_ZH_CN_MATERIALS = {"PE High Density Film": "PE 高密度结膜", "AISI 1045 Steel, cold drawn": "AISI 1045 钢，冷拔",
                      "6061 Alloy": "6061 合金", "Plain Carbon Steel": "普通碳钢"}
NON_CRITICAL = {"check_body_extent", "probe_gdt_constants", "datum_tag", "gtol", "surface_finish", "broken_out_section", "section_cut", "cosmetic_thread", "fillet", "dimension_profile", "ref_plane_coincident",
                "ref_axis", "ref_point", "auto_balloon", "readback_annotations", "export", "interference_check",
                "set_material", "leader_note", "through_hole_diameter", "tray_hole_diameter", "flat_hole_pitch", "general_surface_finish",
                "overall_dimension", "model_edge_dimension", "ordinate_dimensions", "rebuild_drawing_views",
                "section_view", "shaft_dimension", "angular_dimension", "insert_weldment", "weldment_cut_list",
                "bom_balloons", "cut_list_properties", "weld_symbol", "center_marks", "detail_view", "view_line", "select_edges_at",
                "record_plate_drawing", "fit_drawing_weight", "projection_note", "component_notes"}


def _material_catalog_file(database: str) -> Path | None:
    path = Path(database)
    return path if path.is_absolute() and path.suffix.casefold() == ".sldmat" else None


def standard_view_role(view):
    """Read a saved standard view using orientation and sheet rotation."""
    from .compile import SW_VIEW
    orientation = (view.GetOrientationName() or "").casefold()
    angle = math.degrees(view.Angle)
    role = next((role for role, (name, rotation) in SW_VIEW.items()
                 if orientation in (name.casefold(), SW_ZH_CN_VIEWS.get(name, name).casefold())
                 and abs(math.remainder(angle - rotation, 360)) <= 1e-4), None)
    return role


class OpFailed(Exception):
    pass


def sheet_projection(properties) -> str:
    # ISheet.GetProperties2 returns firstAngle as a Boolean packed into a double.
    if not isinstance(properties, (list, tuple)) or len(properties) != 8 or properties[4] not in (-1, 0, 1):
        raise ValueError("SolidWorks returned invalid drawing sheet projection properties")
    return "first_angle" if properties[4] else "third_angle"


def _installed_template(preferred, fallback, *, revision=None):
    """Only replace stale factory preferences within the same SW installation."""
    import os

    if not preferred and revision and os.environ.get("ProgramData"):
        from ...versioning import sw_version_from_revision

        try:
            year = sw_version_from_revision(str(revision))
        except ValueError:
            return preferred
        if year:
            candidate = Path(os.environ["ProgramData"]) / "SolidWorks" / f"SOLIDWORKS {year}" / "templates" / fallback
            if candidate.is_file():
                return str(candidate)
    if not preferred or not isinstance(preferred, str) or not os.environ.get("ProgramData"):
        return preferred
    path = Path(preferred)
    if (path.parent.name.lower() != "templates" or path.parent.parent.parent != Path(os.environ["ProgramData"]) / "SolidWorks"
            or not re.fullmatch(r"SOLIDWORKS 20[0-9]{2}", path.parent.parent.name, re.I)
            or path.exists()):
        return preferred
    candidate = path.with_name(fallback)
    return str(candidate) if candidate.is_file() else preferred


def drawing_template(sw, constants, templates, sheet, key):
    configured = templates.get(f"drawing_{key}") or templates.get(f"drawing_{sheet}")
    preference = getattr(sw, "GetUserPreferenceStringValue", None)
    if configured:
        return configured
    default = preference(constants.swDefaultTemplateDrawing) if preference is not None else ""
    # 出厂 gb_a4 是横向；纵向 A4 只借它新建，再由 stock_sheet_format 换成纵向图框。
    if key == sheet or key == sheet+"_landscape":
        gb = f"gb_{sheet.lower()}.drwdot"
        if isinstance(default, str) and default and (stem := re.fullmatch(r"gb_a[0-4]", Path(default).stem, re.I)):
            sibling = Path(default).with_name(gb)  # 默认模板是别的图幅的国标模板
            if stem[0].lower() != Path(gb).stem and sibling.is_file():
                return str(sibling)
        revision = getattr(sw, "RevisionNumber", None)
        return _installed_template(default, gb, revision=revision() if not default and callable(revision) else None)
    return default


def stock_sheet_format(sw, constants, templates, key, template) -> str | None:
    """图框文件：优先用配置的；纵向 A4 没配置又用着出厂国标模板（横向）时，找本机自带的 a4 - gb.slddrt。"""
    if configured := templates.get(f"sheet_format_{key}"):
        return configured
    if key != "A4" or not isinstance(template, str) or Path(template).stem.casefold() != "gb_a4":
        return None
    if any(templates.get(f"drawing_{k}") for k in ("A4", key)):  # 用户指定的模板照用，不合适时由尺寸检查报出来
        return None
    preference = getattr(sw, "GetUserPreferenceStringValue", None)
    location = getattr(constants, "swFileLocationsSheetFormat", None)
    folders = []
    if preference is not None and location is not None:
        folders = [Path(p) for p in str(preference(location) or "").split(";") if p.strip()]
    root = Path(template).parent.parent
    folders += sorted((root / "lang").glob("*/sheetformat"), key=lambda p: p.parent.name.casefold() != "chinese-simplified")
    return next((str(p) for folder in folders if (p := folder / "a4 - gb.slddrt").is_file()), None)


def drawing_sheets_in_order(drawing, *, view_groups=None):
    """Align GetViews groups with the names in the drawing's tab order."""
    names = drawing.GetSheetNames() or ()
    by_name = {}
    # SolidWorks does not guarantee sheet order in IDrawingDoc.GetViews.
    for views in (drawing.GetViews() or ()) if view_groups is None else view_groups:
        key = views[0].GetName2().casefold()
        if key in by_name:
            raise OpFailed(f"SolidWorks returned drawing sheet {key} more than once")
        by_name[key] = views
    if len(names) != len(by_name) or any(name.casefold() not in by_name for name in names):
        raise OpFailed("SolidWorks sheet names do not match the saved drawing views")
    return [(name, by_name[name.casefold()]) for name in names]


def native_sheet_sizes(drawing) -> tuple[tuple[float, float], ...]:
    original = current = drawing.GetCurrentSheet().GetName()
    sizes = []
    try:
        for name in drawing.GetSheetNames() or ():
            if name != current and not drawing.ActivateSheet(name):
                raise ValueError(f"could not activate drawing sheet {name!r}")
            sheet = drawing.GetCurrentSheet()
            current = sheet.GetName()
            if current != name:
                raise ValueError(f"expected drawing sheet {name!r}, found {current!r}")
            _, width, height = sheet.GetSize()
            sizes.append((width / MM, height / MM))
    finally:
        if drawing.GetCurrentSheet().GetName() != original and not drawing.ActivateSheet(original):
            raise ValueError(f"could not restore active drawing sheet {original!r}")
    return drawing_sheet_sizes(sizes)


def drawing_dimension_id(full_name):
    parts = full_name.split("@") if isinstance(full_name, str) else ()
    return "@".join(parts[:2]) if len(parts) >= 2 and all(parts[:2]) else None


def _coordinate_data(name, definition):
    # As with a component placement, the last three entries before scale
    # are the datum origin in model metres. Inverting would move the origin.
    transform = definition.Transform if definition is not None else None
    data = transform.ArrayData if transform is not None else None
    if (not data or len(data) < 13 or not all(math.isfinite(v) for v in data[:13])
            or not math.isclose(data[12], 1., rel_tol=0, abs_tol=1e-6)):
        raise OpFailed(f"invalid native coordinate system {name}")
    x, y, z = data[:3], data[3:6], data[6:9]
    normal = (x[1]*y[2]-x[2]*y[1], x[2]*y[0]-x[0]*y[2], x[0]*y[1]-x[1]*y[0])
    if (abs(math.hypot(*x)-1) > 1e-6 or abs(math.hypot(*y)-1) > 1e-6
            or abs(math.sumprod(x, y)) > 1e-6 or math.dist(normal, z) > 1e-6):
        raise OpFailed(f"invalid native coordinate axes {name}")
    return data


def _assembly_transform_data(t):
    return [t[0][0], t[1][0], t[2][0], t[0][1], t[1][1], t[2][1], t[0][2], t[1][2], t[2][2],
            t[0][3] * MM, t[1][3] * MM, t[2][3] * MM, 1.0, 0, 0, 0]


def _matrix_from_transform(data):
    return [[*(data[3 * j + i] for j in range(3)), data[9 + i] / MM] for i in range(3)] + [[0., 0., 0., 1.]]


# 本程序建的装配配合：<本件实例名>_<贴合|同轴|平行|定位><轴>，每件正好三个
MANAGED_MATE = re.compile(r"^(.+)_(定位|贴合|同轴|平行)([XYZ])$")


def load_constants(com_module_hint: str = "SOLIDWORKS") -> Any:
    """在注册表中找 'SOLIDWORKS <ver> Constant type library' 并生成 Python 绑定，返回常量命名空间。"""
    import winreg  # type: ignore[import-not-found]

    from win32com.client import gencache  # type: ignore[import-not-found]

    best = None
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "TypeLib") as root:
        for i in range(winreg.QueryInfoKey(root)[0]):
            guid = winreg.EnumKey(root, i)
            try:
                with winreg.OpenKey(root, guid) as k:
                    for j in range(winreg.QueryInfoKey(k)[0]):
                        ver = winreg.EnumKey(k, j)
                        desc = winreg.QueryValue(k, ver)
                        if com_module_hint.lower() in desc.lower() and "constant" in desc.lower():
                            major, minor = (int(x, 16) for x in ver.split("."))
                            if best is None or (major, minor) > best[1:]:
                                best = (guid, major, minor)
            except OSError:
                continue
    if best is None:
        raise OpFailed("SOLIDWORKS constant type library not found in registry")
    mod = gencache.EnsureModule(best[0], 0, best[1], best[2])
    return mod.constants


@contextmanager
def print_note_snapshot(ex):
    """Keep one set of sheet notes only during a read-only pass on an unchanged drawing."""
    if not isinstance(ex, SwExecutor):
        yield
        return
    drawing = ex._qi(ex.model, "DrawingDoc")
    groups = drawing.GetViews() or ()
    sheets = {id(group[0]): tuple(_read_view_notes(ex, group[0])) for group in groups if group}
    try:
        ex._print_groups = groups
        ex._print_sheets = sheets
        yield
    finally:
        ex._print_groups = None
        ex._print_sheets = None
        sheets.clear()


def view_notes(ex, view):
    sheets = getattr(ex, "_print_sheets", None)
    if sheets and id(view) in sheets:
        return iter(sheets[id(view)])
    return _read_view_notes(ex, view)


def _read_view_notes(ex, view):
    """Prefer a single array call, falling back to the note chain on older wrappers."""
    batch = getattr(view, "GetNotes", None)
    if callable(batch):
        items = batch()
        if isinstance(items, (tuple, list)):
            count = getattr(view, "GetNoteCount", None)
            expected = count() if callable(count) else None
            if (items or expected == 0) and (expected is None or expected == len(items)) and all(
                    item is not None for item in items):
                for item in items:
                    yield ex._qi(item, "Note")
                return
    # Older dispatch wrappers may not expose a usable note array.
    first = getattr(view, "GetFirstNote", None)
    raw = first() if callable(first) else None
    while raw is not None:
        note = ex._qi(raw, "Note")
        yield note
        raw = note.GetNext()


def release_document_references(ex):
    """Drop document-owned COM wrappers while retaining saved paths and plain evidence."""
    for name in ("views", "features", "sketch_ctx", "_preview_refs"):
        if hasattr(ex, name):
            setattr(ex, name, {})
    ex._new_sheet_id = None
    ex._preview_part = None
    ex.model = None


_LOG = logging.getLogger("cadmcp.sw")


def _log_step(name, rec):
    title = f"{name} 第 {rec['i'] + 1} 步 {rec['op']}" + (f" {rec['ref']}" if rec.get("ref") else "")
    if rec["ok"]:
        _LOG.debug("%s 完成，%d 毫秒", title, rec["ms"])
    else:
        _LOG.warning("%s 失败，%d 毫秒：%s\n入参 %s\n%s", title, rec["ms"], rec["error"], rec["args"], rec.get("trace", ""))


def close_document(sw, ex):
    title = ex.model.GetTitle()
    if not title:
        raise OpFailed("Cannot close an unidentified SolidWorks document")
    release_document_references(ex)
    sw.CloseDoc(title)


class SwExecutor:
    isolated_readonly_assembly = False
    require_material = False

    def __init__(self, sw, constants=None, material_map: dict[str, tuple[str, str]] | None = None,
                 templates: dict[str, str] | None = None):
        import pythoncom  # type: ignore[import-not-found]
        import win32com.client  # type: ignore[import-not-found]

        self.pythoncom = pythoncom
        self.win32 = win32com.client
        self.sw = sw
        self.c = constants or load_constants()
        self.math = sw.GetMathUtility()
        self.material_map = material_map or {}
        self.templates = templates or {}
        self.model = None
        self.sketch_ctx: dict[str, Any] = {}
        self.features: dict[str, Any] = {}
        self._preview_refs: dict[str, str] = {}
        self.log: list[dict[str, Any]] = []
        self.out_dir: Path | None = None
        self.saved_path: Path | None = None
        self.readback: dict[str, Any] = {}
        self.gb_sheet_format = False
        self.has_sheet_format = False

    # ---------- 运行 ----------
    def run(self, ops: list[NativeOp], out_dir: Path, name: str) -> dict[str, Any]:
        self.out_dir = out_dir
        status = "ok"
        checked_holes = any(op.op == "export" and op.args.get("expected_hole_dimensions") for op in ops)
        failed_holes = []
        for i, op in enumerate(ops):
            t0 = time.perf_counter()
            keep_witnesses = op.op in ("ordinate_dimensions", "formed_hole_pitch")
            rec: dict[str, Any] = {"i": i, "op": op.op, "args": op.args if keep_witnesses else _short(op.args)}
            if op.ref:
                rec["ref"] = op.ref
            # Keep creation failures visible as D024 findings. Throwing a second
            # error on export would leave the previous drawing's passing gate.
            if failed_holes and op.op == "export":
                rec.update(ok=False, ms=0, error="孔尺寸创建失败，已阻止导出并保留已有 PDF：" + "、".join(failed_holes))
                self.log.append(rec)
                continue
            if failed_holes and op.op == "save_as" and op.args["ext"].upper() == ".SLDDRW":
                original = out_dir / (op.args["name"] + op.args["ext"])
                if original.is_file():
                    self.saved_path = original
                    rec.update(ok=False, ms=0, error="孔尺寸创建失败，已保留已有原生工程图")
                    self.log.append(rec)
                    continue
            try:
                handler = getattr(self, "op_" + op.op, None)
                if handler is None:
                    raise OpFailed(f"no handler for op {op.op!r}")
                res = handler(**op.args)
                rec.update(ok=True, result=res if keep_witnesses else _short(res))
            except Exception as e:  # noqa: BLE001
                rec.update(ok=False, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc(limit=4))
                checked_pdf = op.op == "export" and op.args.get("format") == "pdf" and (
                    self.readback.get("title_treatment_cells") or self.readback.get("title_metadata_cells")
                    or self.readback.get(TUBE_ROWS))
                checked_material = op.op == "set_material" and (
                    self.require_material or op.args.get("density_kg_m3") is not None
                    or _material_catalog_file(self.material_map.get(op.args.get("name"), ("", ""))[0]) is not None)
                if op.op not in NON_CRITICAL or op.args.get("required", False) or checked_pdf or checked_material:
                    status = "errors"
                    rec["ms"] = round((time.perf_counter() - t0) * 1000)
                    self.log.append(rec)
                    _log_step(name, rec)
                    break
                status = "warnings" if status == "ok" else status
                if checked_holes and op.op in {"ordinate_dimensions", "through_hole_diameter", "record_plate_drawing"}:
                    failed_holes.append(op.ref or op.args.get("ref") or op.op)
                    rec["error"] += "；孔尺寸未通过，禁止导出 PDF"
            rec["ms"] = round((time.perf_counter() - t0) * 1000)
            self.log.append(rec)
            _log_step(name, rec)
        (out_dir / f"{name}.oplog.json").write_text(json.dumps(self.log, ensure_ascii=False, indent=1, default=str),
                                                     encoding="utf-8")
        platform_files.record(out_dir / f"{name}.oplog.json")
        return {"status": status, "log": self.log}

    # ---------- 工具 ----------
    def _ref_planes(self):
        planes = []
        f = self.model.FirstFeature()
        while f is not None and len(planes) < 3:
            if f.GetTypeName2() == "RefPlane":
                planes.append(f)
            f = f.GetNextFeature()
        if len(planes) < 3:
            raise OpFailed("could not find the three default reference planes")
        return {"Front Plane": planes[0], "Top Plane": planes[1], "Right Plane": planes[2]}

    def _to_sketch(self, xyz_mm) -> tuple[float, float]:
        sk = self.model.SketchManager.ActiveSketch
        xf = sk.ModelToSketchTransform
        pt = self.math.CreatePoint([v * MM for v in xyz_mm])
        sp = pt.MultiplyTransform(xf).ArrayData
        return sp[0], sp[1]

    def _uv_to_xyz(self, uv) -> list[float]:
        ctx = self.sketch_ctx
        if ctx.get("plane"):
            return [uv[0], uv[1], 0.0]
        c = ctx["plane_coord"]
        u, v = uv
        return {"top": [u, v, c], "bottom": [u, v, c], "front": [u, c, v], "back": [u, c, v],
                "left": [c, u, v], "right": [c, u, v]}[ctx["face"]]

    def _sk(self, uv) -> tuple[float, float]:
        if self.sketch_ctx.get("plane") == "Front Plane":
            return uv[0] * MM, uv[1] * MM
        return self._to_sketch(self._uv_to_xyz(uv))

    def _name_last_feature(self, name: str):
        feat = self.model.FeatureByPositionReverse(0)
        if feat is None:
            raise OpFailed(f"feature {name} was not created")
        feat.Name = name
        self.features[name] = feat
        return feat

    def _close_sketch(self):
        """退出当前草图，并把刚生成的草图特征改成计划中的名字（如 SK_Base）。"""
        if self.model.SketchManager.ActiveSketch is not None:
            self.model.SketchManager.InsertSketch(True)
            pending = self.sketch_ctx.pop("pending_name", None)
            if pending:
                i = 0
                feat = self.model.FeatureByPositionReverse(i)
                # Sheet-metal documents retain a flat-pattern feature below new sketches.
                while feat is not None:
                    kind = feat.GetTypeName2
                    if (kind() if callable(kind) else kind) not in ("FlatPattern", "FlatPatternFolder"):
                        break
                    i += 1
                    feat = self.model.FeatureByPositionReverse(i)
                if feat is not None:
                    try:
                        feat.Name = pending
                    except Exception:  # noqa: BLE001 — 改名失败不影响建模
                        pass
                    self.features[pending] = feat

    def _select_sketch(self, name: str):
        self._close_sketch()
        feat = self.features.get(name)
        if feat is None:
            raise OpFailed(f"sketch {name} not found")
        self.model.ClearSelection2(True)
        if not feat.Select2(False, 0):
            raise OpFailed(f"could not select sketch {name}")

    # ---------- 文档 ----------
    def op_new_document(self, kind: str, template: str = ""):
        pref = {"part": self.c.swDefaultTemplatePart, "assembly": self.c.swDefaultTemplateAssembly}[kind]
        tpl = template or self.templates.get(kind)
        if not tpl:
            default = self.sw.GetUserPreferenceStringValue(pref)
            fallback = "gb_part.prtdot" if kind == "part" else "gb_assembly.asmdot"
            tpl = _installed_template(default, fallback, revision=None if default else self.sw.RevisionNumber())
            if not tpl:
                raise OpFailed(f"no default {kind} template or matching installed {fallback}")
        if isinstance(tpl, str) and tpl:
            tpl = str(Path(tpl))
        self.model = self.sw.NewDocument(tpl, 0, 0, 0)
        if self.model is None:
            raise OpFailed(f"NewDocument failed for template {tpl!r}")
        self._preview_part = self.model if kind == "part" else None
        self._preview_refs = {}
        return {"template": tpl}

    def op_set_units(self, system: str):
        ok = self.model.Extension.SetUserPreferenceInteger(self.c.swUnitSystem, 0, self.c.swUnitSystem_MMGS)
        return {"ok": bool(ok)}

    def op_add_global_variable(self, name: str, equation: str):
        idx = self.model.GetEquationMgr().Add2(-1, equation, True)
        if idx < 0:
            raise OpFailed(f"equation rejected: {equation}")
        return {"index": idx}

    def op_set_material(self, database: str, name: str, density_kg_m3: float | None = None):
        with self._material_source(name, density_kg_m3) as (db, mat), self._material_catalog_location(db):
            self.model.SetMaterialPropertyName2("", db, mat)
            got = self.model.GetMaterialPropertyName2("", "")
            localized = SW_ZH_CN_MATERIALS.get(mat) if density_kg_m3 is None else None
            if (not got or got[0] != mat) and localized:
                self.model.SetMaterialPropertyName2("", db, localized)
                got = self.model.GetMaterialPropertyName2("", "")
        if not got or not got[0] or got[0] not in {mat, localized}:
            known = MATERIALS.get(name, {}).get("density")
            if density_kg_m3 is None and known and name not in self.material_map:
                return self.op_set_material(database, name, known)  # SW 自带库没有的牌号（如 POM）：按平台的密度建一个
            raise OpFailed(f"material {mat!r} not found in {db!r}；请在节点配置 material_map 中映射")
        return {"material": got[0]}

    @contextmanager
    def _material_source(self, name: str, density_kg_m3: float | None):
        if density_kg_m3 is None:
            yield self.material_map.get(name, ("SOLIDWORKS Materials", name))
            return
        catalog = ElementTree.Element("mstns:materials", {"xmlns:mstns": "http://www.solidworks.com/sldmaterials",
                                                          "version": "2008.03"})
        classification = ElementTree.SubElement(catalog, "classification", name="CADMCP")
        material = ElementTree.SubElement(classification, "material", name=name, description="Specified material density")
        properties = ElementTree.SubElement(material, "physicalproperties")
        ElementTree.SubElement(properties, "DENS", displayname="Density", value=str(density_kg_m3))
        data = ElementTree.tostring(catalog, encoding="utf-8", xml_declaration=True)
        # SOLIDWORKS resolves material databases by name. A material with a
        # different density needs a distinct name even within the same session.
        key = hashlib.sha256(data).hexdigest()[:16]
        with tempfile.TemporaryDirectory(prefix=".solidworks-material-", dir=self.out_dir) as folder:
            file = Path(folder) / f"cadmcp-density-{key}.sldmat"
            file.write_bytes(data)
            yield str(file), name

    @contextmanager
    def _material_catalog_location(self, database: str):
        catalog = _material_catalog_file(database)
        if catalog is None:
            yield
            return
        if not catalog.is_file():
            raise OpFailed(f"SolidWorks material database {catalog} does not exist")
        option = self.c.swFileLocationsMaterialDatabases
        previous = self.sw.GetUserPreferenceStringValue(option) or ""
        folder = catalog.parent
        if folder in {Path(location.strip()) for location in previous.split(";") if location.strip()}:
            yield
            return
        locations = ";".join(location for location in (previous.rstrip(";"), str(folder)) if location)
        try:
            if not self.sw.SetUserPreferenceStringValue(option, locations):
                raise OpFailed(f"SolidWorks could not load the material database location {folder}")
            yield
        finally:
            if (self.sw.GetUserPreferenceStringValue(option) != previous
                    and not self.sw.SetUserPreferenceStringValue(option, previous)):
                raise OpFailed("SolidWorks could not restore the material database locations")

    def op_set_custom_properties(self, properties: dict[str, str]):
        mgr = self.model.Extension.CustomPropertyManager("")
        radial = any(k.startswith("CADMCP_RADIAL_") for k in properties)
        for k, v in properties.items():
            result = mgr.Add3(k, self.c.swCustomInfoText, str(v), self.c.swCustomPropertyReplaceValue)
            if (k == "CADMCP_BOM_KIND" or (radial and k.startswith("CADMCP_"))) and result != self._k(
                    "swCustomInfoAddResult_AddedOrChanged", 0):
                raise OpFailed(f"SolidWorks could not set {k}: {result}")
        return {"count": len(properties)}

    def op_fit_gb_signatures(self):
        if not self.gb_sheet_format:
            return {}
        from .sheet_format import fit_signatures

        return {"horizontal_clearance_mm": fit_signatures(self)}

    def op_fit_drawing_weight(self, expected: str):
        if not self.has_sheet_format or not expected:
            return {}
        from .sheet_format import fit_weight

        return fit_weight(self, expected)

    def op_fit_drawing_treatment(self, expected: str):
        if not self.has_sheet_format or not expected:
            return {}
        from .title_treatment import fit

        if cells := fit(self, expected):
            self.readback["title_treatment_cells"] = cells
        return {"cells": cells}

    def op_record_title_metadata(self, expected: dict[str, str], gb_quantity: bool = False):
        if gb_quantity:
            from .title_metadata import insert_gb_quantity

            if not self.has_sheet_format or not getattr(self, "_stock_quantity_frame", False):
                raise OpFailed("Quantity placement requires the embedded GB A2/A3 format")
            insert_gb_quantity(self, expected["Quantity"])
        if not self.has_sheet_format:
            return {}
        from .title_metadata import record

        if not self.gb_sheet_format:
            expected = {field: value for field, value in expected.items() if field != "Weight"}
        if not expected:
            return {}
        if cells := record(self, expected):
            self.readback["title_metadata_cells"] = cells
        if gb_quantity and [c["text"] for c in cells if c["property"] == "Quantity"] != [
                f'单台用量 {expected["Quantity"]} pcs']:
            raise OpFailed("Could not confirm the linked quantity, label and unit in one title cell")
        return {"cells": cells}

    # ---------- 草图 ----------
    def op_sketch_on_plane(self, sketch: str, plane: str):
        self._close_sketch()
        self.model.ClearSelection2(True)
        plane_feature = self.features.get(plane)
        if plane_feature is None:
            plane_feature = self._ref_planes()[plane]
        if not plane_feature.Select2(False, 0):
            raise OpFailed(f"could not select {plane}")
        self.model.SketchManager.InsertSketch(True)
        self.sketch_ctx = {"name": sketch, "plane": plane}
        return self._name_active_sketch(sketch)

    def op_sketch_on_face(self, sketch: str, face: str, ray_from, ray_dir, bbox, plane_coord: float,
                          face_normal=None, verify_entry=False):
        self._close_sketch()
        self.model.ClearSelection2(True)
        p = [v * MM for v in ray_from]
        ok = self.model.Extension.SelectByRay(p[0], p[1], p[2], ray_dir[0], ray_dir[1], ray_dir[2],
                                              0.0005, self.c.swSelFACES, False, 0, 0)
        def matches_entry(candidate):
            if candidate is None or not self._qi(candidate.GetSurface(), "Surface").IsPlane():
                return False
            axis = {"left": 0, "right": 0, "front": 1, "back": 1, "top": 2, "bottom": 2}[face]
            box = candidate.GetBox()
            return (box and abs(candidate.Normal[axis] + ray_dir[axis]) < 1e-7
                    and all(abs(box[i] - plane_coord * MM) < self._EPS for i in (axis, axis + 3)))

        if ok and verify_entry:
            hit = self._qi(self.model.SelectionManager.GetSelectedObject6(1, -1), "Face2")
            if not matches_entry(hit):
                self.model.ClearSelection2(True)
                ok = False
        if face_normal is not None:
            selected = self._qi(self.model.SelectionManager.GetSelectedObject6(1, -1), "Face2") if ok else None
            if (selected is None or not self._qi(selected.GetSurface(), "Surface").IsPlane()
                    or math.dist(selected.Normal, face_normal) > 1e-6):
                raise OpFailed(f"{sketch}: SolidWorks did not select the planned angled face")
        if not ok:
            # A counterbore's first ray can pass through its already cut pilot hole.
            # Select an actual planar face at the required machining depth instead.
            part = self._qi(self.model, "PartDoc")
            for body in part.GetBodies2(self._k("swSolidBody", 0), False) or ():
                for raw_face in self._qi(body, "Body2").GetFaces() or ():
                    candidate = self._qi(raw_face, "Face2")
                    if matches_entry(candidate) and self._qi(candidate, "Entity").Select4(False, None):
                        ok = True
                        break
                if ok:
                    break
        if not ok:
            raise OpFailed(f"SelectByRay found no face for {face}")
        self.model.SketchManager.InsertSketch(True)
        self.sketch_ctx = {"name": sketch, "face": face, "bbox": bbox, "plane_coord": plane_coord}
        return self._name_active_sketch(sketch)

    def _name_active_sketch(self, sketch: str):
        if self.model.SketchManager.ActiveSketch is None:
            raise OpFailed("no active sketch")
        self.sketch_ctx["pending_name"] = sketch
        return {"sketch": sketch}

    def op_sketch_center_rectangle(self, sketch: str, center, width: float, height: float):
        sm = self.model.SketchManager
        corner = self._sk((center[0] + width / 2, center[1] + height / 2))
        if self.sketch_ctx.get("face") and any(center):
            # On an existing face CENTER RECTANGLE can infer a midpoint at the face origin.
            # Creating from the two planned corners avoids changing an offset cut profile.
            other = self._sk((center[0] - width / 2, center[1] - height / 2))
            left, right = sorted((corner[0], other[0]))
            bottom, top = sorted((corner[1], other[1]))
            previous = sm.AddToDB
            sm.AddToDB = True
            try:
                segs = sm.CreateCornerRectangle(left, top, 0, right, bottom, 0)
            finally:
                sm.AddToDB = previous
        else:
            cx, cy = self._sk(center)
            segs = sm.CreateCenterRectangle(cx, cy, 0, corner[0], corner[1], 0)
        if segs is None:
            raise OpFailed(f"SolidWorks did not create the rectangle for {sketch}")
        self.sketch_ctx["rect"] = (center, width, height)
        return {"segments": len(segs)}

    def op_sketch_rounded_rectangle(self, sketch, center, width, height, radius):
        """Draw tangent arcs directly. Vertex picks on a rear face can miss corners."""
        cx, cy = center
        x, y = width / 2, height / 2
        if not 0 < radius <= min(x, y):
            raise OpFailed(f"{sketch}: invalid corner radius")
        dx, dy = x - radius, y - radius
        mid = radius / math.sqrt(2)

        def point(u, v):
            return (*self._sk((cx + u, cy + v)), 0.)

        # Start and end tangencies and an interior point of each quarter arc.
        arcs = [
            (point(dx, -y), point(x, -dy), point(dx + mid, -dy - mid)),
            (point(x, dy), point(dx, y), point(dx + mid, dy + mid)),
            (point(-dx, y), point(-x, dy), point(-dx - mid, dy + mid)),
            (point(-x, -dy), point(-dx, -y), point(-dx - mid, -dy - mid)),
        ]
        sm = self.model.SketchManager
        previous = sm.AddToDB
        sm.AddToDB = True
        try:
            for i, (start, end, through) in enumerate(arcs):
                last = arcs[i - 1][1]
                if last != start and sm.CreateLine(*last, *start) is None:
                    raise OpFailed(f"{sketch}: missing straight edge {i + 1}")
                if sm.Create3PointArc(*start, *end, *through) is None:
                    raise OpFailed(f"{sketch}: missing corner arc {i + 1}")
        finally:
            sm.AddToDB = previous
        self.sketch_ctx["rect"] = (center, width, height)
        self.sketch_ctx["filleted_rect"] = True
        return {"corners": len(arcs)}

    def op_sketch_circle(self, sketch: str, center, diameter: float):
        x, y = self._sk(center)
        if self.model.SketchManager.CreateCircleByRadius(x, y, 0, diameter / 2 * MM) is None:
            raise OpFailed("CreateCircleByRadius failed")
        return {}

    def op_sketch_circles(self, sketch: str, points, diameter: float):
        sm = self.model.SketchManager
        circles = []
        sm.AddToDB = True  # 关闭自动推理/捕捉，避免点被吸附
        try:
            for p in points:
                x, y = self._to_sketch(p)
                segment = sm.CreateCircleByRadius(x, y, 0, diameter / 2 * MM)
                if segment is None:
                    raise OpFailed(f"circle at {p} failed")
                circles.append((segment, p, (x, y)))
        finally:
            sm.AddToDB = False
        self.sketch_ctx["circles"] = circles
        return {"count": len(points)}

    def op_hole_sketch_dimensions(self, sketch: str, diameter: float, datum_uv=None, links=None):
        sm = self.model.SketchManager
        active = sm.ActiveSketch
        circles = self.sketch_ctx.get("circles", ())
        if active is None or not circles:
            raise OpFailed(f"{sketch}: no active round hole sketch")

        x0, y0 = datum_uv or (0, 0)
        origin = self._sk((x0, y0))
        u, v = self._sk((x0 + 1, y0)), self._sk((x0, y0 + 1))
        tol = 1e-8  # meters in the local sketch frame

        def aligned(point, axis):
            return math.isclose(abs(point[axis] - origin[axis]), MM, abs_tol=tol)

        if aligned(u, 0) and aligned(v, 1):
            labels = ("U", "V")
        elif aligned(v, 0) and aligned(u, 1):
            labels = ("V", "U")
        elif datum_uv is not None:
            dx = tuple(round((p - q) / MM, 6) for p, q in zip(u, origin))
            dy = tuple(round((p - q) / MM, 6) for p, q in zip(v, origin))
            raise OpFailed(f"{sketch}: a plate locating sketch must align with model X and Y (X = {dx}, Y = {dy})")
        else:
            labels = ("SketchX", "SketchY")
        sm.AddToDB = True
        try:
            datum = sm.CreatePoint(*origin, 0)
        finally:
            sm.AddToDB = False
        if datum is None:
            raise OpFailed(f"{sketch}: could not create the hole locating datum")
        datum = self._qi(datum, "SketchPoint")

        def select(*items):
            self.model.ClearSelection2(True)
            if not all(item.Select4(i > 0, None) for i, item in enumerate(items)):
                raise OpFailed(f"{sketch}: could not select the hole circle or locating points")

        def add_dimension(method, name, location, expected):
            shown = method(*(coord * MM for coord in location))
            dim = shown.GetDimension2(0) if shown is not None else None
            if (dim is None or dim.DrivenState != self._k("swDimensionDriving", 2)
                    or not math.isclose(abs(float(dim.SystemValue)), expected, rel_tol=0, abs_tol=tol)):
                raise OpFailed(f"{sketch}: {name} is missing, non-driving or incorrect")
            dim.Name = name
            if dim.Name != name:
                raise OpFailed(f"{sketch}: could not name the native dimension {name}")
            names.append(name)

        toggle = self._const(["swInputDimValOnCreate"])
        initial_prompt = self.sw.GetUserPreferenceToggle(toggle) if toggle is not None else None
        names, centers = [], []
        try:
            if toggle is not None:
                self.sw.SetUserPreferenceToggle(toggle, False)
            select(datum)
            self.model.SketchAddConstraints("sgFIXED")
            for index, (segment, (x, y, z), expected) in enumerate(circles, 1):
                arc = self._qi(segment, "SketchArc")
                center = self._qi(arc.GetCenterPoint2(), "SketchPoint")
                centers.append((center, expected))
                prefix = f"Hole{index}"
                if index == 1:
                    select(segment)
                    add_dimension(self.model.AddDiameterDimension2, "Hole1Diameter", (x + 8, y + 8, z), diameter * MM)
                else:
                    select(circles[0][0], segment)
                    self.model.SketchAddConstraints("sgSAMELENGTH")
                distances = tuple(abs(value - base) for value, base in zip(expected, origin))
                if max(distances) <= tol:
                    select(datum, center)
                    self.model.SketchAddConstraints(self.SKETCH_RELATION["coincident"])
                    continue
                methods = (self.model.AddHorizontalDimension2, self.model.AddVerticalDimension2)
                for axis, (label, method, length) in enumerate(zip(labels, methods, distances)):
                    select(datum, center)
                    if length <= tol:
                        self.model.SketchAddConstraints(self.SKETCH_RELATION["same_x" if axis == 0 else "same_y"])
                    else:
                        add_dimension(method, prefix + label, (x + 6, y - 6, z), length)
            if active.GetConstrainedStatus() != self._k("swFullyConstrained", 3):
                raise OpFailed(f"{sketch}: round hole sketch is not fully defined")
            if any(math.dist((point.X, point.Y), expected) > tol for point, expected in centers):
                raise OpFailed(f"{sketch}: constraining the sketch moved a hole center")
            if any(not math.isclose(self._qi(segment, "SketchArc").GetRadius() * 2, diameter * MM,
                                    rel_tol=0, abs_tol=tol) for segment, _, _ in circles):
                raise OpFailed(f"{sketch}: constraining the sketch changed a hole diameter")
        finally:
            self.model.ClearSelection2(True)
            if toggle is not None:
                self.sw.SetUserPreferenceToggle(toggle, bool(initial_prompt))
        if links:
            from .plate_links import bind

            bind(self, sketch, links, names)
        return {"dimensions": names, "holes": len(circles)}

    def op_sketch_points(self, sketch: str, points):
        sm = self.model.SketchManager
        for p in points:
            x, y = self._to_sketch(p)
            sm.CreatePoint(x, y, 0)
        return {"count": len(points)}

    def op_sketch_slot(self, sketch: str, length: float, width: float, center, angle: float):
        a = math.radians(angle)
        dx, dy = (length - width) / 2 * math.cos(a), (length - width) / 2 * math.sin(a)
        p1 = self._sk((center[0] - dx, center[1] - dy))
        p2 = self._sk((center[0] + dx, center[1] + dy))
        res = self.model.SketchManager.CreateSketchSlot(self.c.swSketchSlotCreationType_line,
                                                        self.c.swSketchSlotLengthType_CenterCenter, width * MM,
                                                        p1[0], p1[1], 0, p2[0], p2[1], 0, 0, 0, 0, 1, False)
        if res is None:
            raise OpFailed("CreateSketchSlot failed")
        return {}

    def op_sketch_slot_uv(self, sketch: str, end1, end2, width: float):
        p1, p2 = self._sk(end1), self._sk(end2)
        res = self.model.SketchManager.CreateSketchSlot(self.c.swSketchSlotCreationType_line,
                                                        self.c.swSketchSlotLengthType_CenterCenter, width * MM,
                                                        p1[0], p1[1], 0, p2[0], p2[1], 0, 0, 0, 0, 1, False)
        if res is None:
            raise OpFailed("CreateSketchSlot failed")
        return {}

    def op_sketch_polyline_closed(self, sketch: str, points):
        sm = self.model.SketchManager
        pts = [self._sk(p) for p in points]
        # Inference can snap both ends of a short bevel to the sketch origin.
        previous = sm.AddToDB
        sm.AddToDB = True
        try:
            for i, (a, b) in enumerate(zip(pts, pts[1:] + pts[:1])):
                if sm.CreateLine(a[0], a[1], 0, b[0], b[1], 0) is None:
                    raise OpFailed(f"{sketch}: CreateLine failed at edge {i + 1}")
        finally:
            sm.AddToDB = previous
        self.sketch_ctx["polygon"] = True
        return {"edges": len(pts)}

    def op_sketch_shaft_half_profile(self, sketch: str, steps, axis: str, chamfer: float = 0.0, end_tapers=None):
        # Right Plane（YZ）上画半剖面：草图坐标用模型 (0, y, z) 换算；两端倒角直接画进轮廓（不依赖选边）
        sm = self.model.SketchManager
        c = chamfer
        total = sum(L for L, _ in steps)
        pts = [(0.0, 0.0, 0.0)]
        tapers = end_tapers or {}
        start = tapers.get("start")
        end = tapers.get("end")
        if c:
            pts += [(0.0, steps[0][1] / 2 - c, 0.0), (0.0, steps[0][1] / 2, c)]
        z = 0.0
        for i, (L, d) in enumerate(steps):
            if start and i == 0:
                pts += [(0.0, start[1] / 2, z), (0.0, d / 2, z + start[0])]
            elif not (c and i == 0):
                pts.append((0.0, d / 2, z))
            z += L
            if end and i == len(steps) - 1:
                pts += [(0.0, d / 2, z - end[0]), (0.0, end[1] / 2, z)]
            elif c and i == len(steps) - 1:
                pts += [(0.0, d / 2, z - c), (0.0, d / 2 - c, z)]
            else:
                pts.append((0.0, d / 2, z))
        pts.append((0.0, 0.0, total))
        if tapers:
            pts = [point for i, point in enumerate(pts) if not i or point != pts[i - 1]]
        sk_pts = [self._to_sketch(p) for p in pts]
        for a, b in zip(sk_pts, sk_pts[1:] + sk_pts[:1]):
            sm.CreateLine(a[0], a[1], 0, b[0], b[1], 0)
        a, b = self._to_sketch((0, 0, -5)), self._to_sketch((0, 0, z + 5))
        sm.CreateCenterLine(a[0], a[1], 0, b[0], b[1], 0)
        return {"points": len(pts)}

    def op_driving_shaft_profile(self, steps):
        from .shaft import make_profile

        return make_profile(self, steps)

    def op_verify_shaft_end_tapers(self, steps, tapers):
        from .shaft import verify_end_tapers

        measured = verify_end_tapers(self, steps, tapers)
        self.readback["shaft_end_tapers"] = measured
        return measured

    def op_verify_shaft(self, expected=None):
        from .shaft import read

        measured = read(self, expected)
        if measured is not None:
            self.readback["shaft"] = measured
        return measured or {}

    def op_verify_plate(self, overrides=None, expected_links=None):
        from .plate import read

        return read(self, overrides, expected_links=expected_links) or {}

    def op_sketch_slot_3d(self, sketch: str, end1, end2, width: float):
        p1, p2 = self._to_sketch(end1), self._to_sketch(end2)
        res = self.model.SketchManager.CreateSketchSlot(self.c.swSketchSlotCreationType_line,
                                                        self.c.swSketchSlotLengthType_CenterCenter, width * MM,
                                                        p1[0], p1[1], 0, p2[0], p2[1], 0, 0, 0, 0, 1, False)
        if res is None:
            raise OpFailed("CreateSketchSlot failed")
        return {}

    def op_sketch_polyline_3d(self, sketch: str, points, centerline=None, exact: bool = False):
        sm = self.model.SketchManager
        if exact:
            previous = sm.AddToDB
            try:
                sm.AddToDB = True
                return self.op_sketch_polyline_3d(sketch, points, centerline)
            finally:
                sm.AddToDB = previous
        sk = [self._to_sketch(p) for p in points]
        for a, b in zip(sk, sk[1:] + sk[:1]):
            if sm.CreateLine(a[0], a[1], 0, b[0], b[1], 0) is None:
                raise OpFailed("CreateLine failed")
        if centerline:
            a, b = self._to_sketch(centerline[0]), self._to_sketch(centerline[1])
            if sm.CreateCenterLine(a[0], a[1], 0, b[0], b[1], 0) is None:
                raise OpFailed("sketch centerline failed")
        return {"edges": len(sk)}

    def op_sketch_circle_3d(self, sketch: str, center, diameter: float):
        c = self._to_sketch(center)
        if self.model.SketchManager.CreateCircleByRadius(c[0], c[1], 0, diameter / 2 * MM) is None:
            raise OpFailed("CreateCircleByRadius failed")
        return {}

    def op_insert_weldment(self):
        if self.model.FeatureManager.InsertWeldmentFeature() is None:
            raise OpFailed("InsertWeldmentFeature failed")
        return {}

    def op_extrude_body(self, feature: str, sketch: str, start_offset: float, depth: float):
        """独立实体（Merge=False）：从草图平面偏移 start_offset（可为负）开始拉伸 depth。"""
        self._select_sketch(sketch)
        fm = self.model.FeatureManager
        t0 = self.c.swStartOffset if abs(start_offset) > 1e-9 else 0
        feat = fm.FeatureExtrusion3(True, False, False, self.c.swEndCondBlind, 0, depth * MM, 0,
                                    False, False, False, False, 0, 0, False, False, False, False,
                                    False, True, True, t0, abs(start_offset) * MM, start_offset < 0)
        if feat is None:
            raise OpFailed(f"FeatureExtrusion3 (body {feature}) failed")
        feat.Name = feature
        self.features[feature] = feat
        return {"feature": feature}

    def op_cut_list_properties(self, rows):
        """更新切割清单，并按实体名把规格/长度写到对应切割清单项（文件夹）的属性。"""
        m = self.model
        m.ForceRebuild3(False)
        folders, f, done = [], m.FirstFeature(), set()
        for _ in range(20000):
            if f is None:
                break
            tn = str(f.GetTypeName2())
            if tn == "SolidBodyFolder":
                try:
                    f.GetSpecificFeature2().UpdateCutList()
                except Exception:  # noqa: BLE001
                    pass
            elif tn == "CutListFolder":
                folders.append(f)
            f = f.GetNextFeature()
        if not folders:  # 切割清单文件夹在 SolidBodyFolder 下：遍历子特征
            f = m.FirstFeature()
            for _ in range(20000):
                if f is None:
                    break
                if str(f.GetTypeName2()) == "SolidBodyFolder":
                    sub = f.GetFirstSubFeature()
                    for _ in range(5000):
                        if sub is None:
                            break
                        if str(sub.GetTypeName2()) == "CutListFolder":
                            folders.append(sub)
                        sub = sub.GetNextSubFeature()
                f = f.GetNextFeature()
        by_body = {b: r for r in rows for b in r["bodies"]}
        for fd in folders:
            try:
                bodies = fd.GetSpecificFeature2().GetBodies() or []
                names = [str(b.Name) for b in bodies]
            except Exception:  # noqa: BLE001
                continue
            r = next((by_body[n] for n in names if n in by_body), None)
            if r is None:
                continue
            mgr = fd.CustomPropertyManager
            for k, v in r["props"].items():
                mgr.Add3(k, self.c.swCustomInfoText, str(v), self.c.swCustomPropertyReplaceValue)
            done.add(id(r))
        self.readback["cut_list_folders"] = len(folders)
        if len(done) < len(rows):
            raise OpFailed(f"cut list: {len(done)}/{len(rows)} rows matched {len(folders)} folders "
                           "(检查实体名是否保留、切割清单是否自动更新)")
        return {"folders": len(folders), "rows": len(rows)}

    def op_weld_symbol(self, view: str, size: float, both_sides: bool, all_around: bool, count: int, process: str,
                       at, pos, at_model, fallback_text: str, ref: str):
        """原生焊接符号；任一步失败退回带引线注释（leader_note）。符号代码可在节点配置 templates.weld_fillet_symbol 覆盖。"""
        sym = self.templates.get("weld_fillet_symbol", "<WELD-FILLET>")
        k = f"{size:g}"
        try:
            self.model.ClearSelection2(True)
            if not self.model.Extension.SelectByID2("", "EDGE", at[0], at[1], 0, False, 0, None, 0):
                raise OpFailed("no edge at weld location")
            ws = self.model.InsertWeldSymbol3()
            if ws is None:
                raise OpFailed("InsertWeldSymbol3 returned None")
            right = f"{count}处" if count > 1 else ""
            if not ws.SetText(True, k, sym, right, "", 0):
                raise OpFailed("WeldSymbol.SetText (arrow side) failed")
            if both_sides:
                ws.SetText(False, k, sym, right, "", 0)
            if all_around:
                try:
                    ws.SetPeripheral(True)
                except Exception:  # noqa: BLE001
                    pass
            if process:
                try:
                    ws.SetProcess(True, process)
                except Exception:  # noqa: BLE001
                    pass
            ws.GetAnnotation().SetPosition2(pos[0], pos[1], 0)
            self.readback["weld_symbols"] = self.readback.get("weld_symbols", 0) + 1
            return {"native": True}
        except Exception as e:  # noqa: BLE001
            self.op_leader_note(view=view, text=fallback_text, at_model=at_model, ref=ref)
            self.readback["weld_symbols"] = self.readback.get("weld_symbols", 0) + 1
            self.readback.setdefault("weld_symbol_fallback", []).append(f"{ref}: {e}")
            return {"native": False, "fallback": str(e)}

    def op_weldment_cut_list(self, view: str, anchor: str, rows, header_bottom: bool = True):
        v = self.views.get(view) if hasattr(self, "views") else None
        tpl = self.templates.get("cut_list", "")
        tb = None if v is None else v.InsertWeldmentTable(False, 0.0, 0.0, 1, tpl, "")
        if tb is None:
            raise OpFailed("InsertWeldmentTable failed (cut list in notes)")
        tbl = self._qi(tb, "ITableAnnotation")
        if header_bottom:
            try:
                tbl.SetHeader(self._k("swTableHeader_Bottom", 2), 1)
            except Exception:  # noqa: BLE001
                pass
        # 回读：每行 [序号, 长度/说明, 数量]（列名按模板：LENGTH/长度、QTY/数量）
        got = []
        try:
            nr, nc = int(tbl.RowCount or 0), int(tbl.ColumnCount or 0)
            hdr_row = nr - 1 if header_bottom else 0
            heads = [str(tbl.Text(hdr_row, c)).upper() for c in range(nc)]
            col = lambda *names: next((i for i, h in enumerate(heads) if any(n in h for n in names)), None)  # noqa: E731
            ci, cl, cq = col("ITEM", "序号", "项目"), col("LENGTH", "长度"), col("QTY", "数量")
            for r in range(nr):
                if r == hdr_row or cl is None or cq is None:
                    continue
                got.append([str(tbl.Text(r, ci)).strip() if ci is not None else "",
                            str(tbl.Text(r, cl)).strip(), str(tbl.Text(r, cq)).strip()])
        except Exception:  # noqa: BLE001
            got = []
        if got:
            self.readback["cut_list_rows"] = got
        return {"rows": len(rows), "readback_rows": len(got)}

    def op_keyway_cut(self, feature: str, sketch: str, start_offset: float, depth: float, flip: bool = False):
        """从草图平面偏移 start_offset 处开始、沿法向切 depth（键槽底面 = 轴心 + d/2 - t1）。"""
        self._select_sketch(sketch)
        fm = self.model.FeatureManager
        feat = None
        for fl in (flip, not flip):
            feat = fm.FeatureCut4(True, fl, False, self.c.swEndCondBlind, 0, depth * MM, 0, False, False, False, False,
                                  0, 0, False, False, False, False, False, True, True, True,
                                  True, False, self.c.swStartOffset, start_offset * MM, fl, False)
            if feat is not None:
                break
        if feat is None:
            raise OpFailed("keyway FeatureCut4 failed")
        feat.Name = feature
        self.features[feature] = feat
        return {"feature": feature}

    # 草图几何关系 → IModelDoc2.SketchAddConstraints 的关系 ID（字符串，SW API 帮助 "sgXXX"）
    # SW 2024 silently ignores sgVERTPOINTS2D. Two sketch points require the
    # full relation name, distinct from the constraint for a single line.
    SKETCH_RELATION = {"coincident": "sgCOINCIDENT", "same_x": "sgVERTICALPOINTS2D", "same_y": "sgHORIZONTALPOINTS2D",
                       "horizontal": "sgHORIZONTAL2D", "vertical": "sgVERTICAL2D"}

    def _sketch_pick(self, pick, append: bool) -> bool:
        """pick = [u, v, kind]（草图平面 mm）；kind: seg 草图线段/圆弧上一点 | pt 草图点 | origin 草图原点。"""
        u, v, kind = pick
        ext = self.model.Extension
        if kind == "origin":
            # TODO(实机核对): 中文版 SW 原点名可能为 "Point1@原点"；失败时退回按坐标选 EXTSKETCHPOINT
            return bool(ext.SelectByID2("Point1@Origin", "EXTSKETCHPOINT", 0, 0, 0, append, 0, None, 0)
                        or ext.SelectByID2("", "EXTSKETCHPOINT", 0, 0, 0, append, 0, None, 0))
        x, y = self._sk((u, v))
        if kind == "pt" and (center := self.sketch_ctx.get("rect_center")) is not None:
            if math.dist((center.X, center.Y), (x, y)) < 1e-8:
                return bool(center.Select4(append, None))
        if kind == "seg" and self.sketch_ctx.get("polygon"):
            # The dimension planner picks straight edges at their midpoints.
            # A graphics pick can hit a neighbour on short, stepped profiles.
            sketch = self.model.SketchManager.ActiveSketch
            hits = []
            for raw in sketch.GetSketchSegments() or ():
                segment = self._qi(raw, "SketchSegment")
                if segment.ConstructionGeometry or segment.GetType() != self._k("swSketchLINE", 0):
                    continue
                line = self._qi(raw, "SketchLine")
                a = self._qi(line.GetStartPoint2(), "SketchPoint")
                b = self._qi(line.GetEndPoint2(), "SketchPoint")
                if math.hypot((a.X+b.X)/2-x, (a.Y+b.Y)/2-y) < 1e-8:
                    hits.append(segment)
            return len(hits) == 1 and bool(hits[0].Select4(append, None))
        if kind == "pt" and self.sketch_ctx.get("polygon"):
            # Prefer the actual sketch point over the screen-space pick radius.
            sketch = self.model.SketchManager.ActiveSketch
            points = [self._qi(raw, "SketchPoint") for raw in sketch.GetSketchPoints2() or ()]
            hits = [point for point in points if math.hypot(point.X - x, point.Y - y) < 1e-8]
            if hits:
                return len(hits) == 1 and bool(hits[0].Select4(append, None))
        typ = "SKETCHSEGMENT" if kind == "seg" else "SKETCHPOINT"
        selected = ext.SelectByID2("", typ, x, y, 0, append, 0, None, 0)
        if not selected or kind != "pt":
            return bool(selected)
        # Coordinate picks can hit a nearby vertex when the requested sketch point does not exist.
        manager = self.model.SelectionManager
        point = self._qi(manager.GetSelectedObject6(manager.GetSelectedObjectCount2(-1), -1), "SketchPoint")
        return point is not None and math.hypot(point.X - x, point.Y - y) < 1e-8

    def _rectangle_center_point(self, sk):
        center, _, _ = self.sketch_ctx["rect"]
        xy = self._sk(center)
        for raw in sk.GetSketchPoints2() or ():
            point = self._qi(raw, "SketchPoint")
            if math.dist((point.X, point.Y), xy) < 1e-8:
                return point

        # CreateCenterRectangle can leave the intersection of its diagonals without a point.
        for raw in sk.GetSketchSegments() or ():
            segment = self._qi(raw, "SketchSegment")
            if not segment.ConstructionGeometry or segment.GetType() != self._k("swSketchLINE", 0):
                continue
            line = self._qi(raw, "SketchLine")
            a = self._qi(line.GetStartPoint2(), "SketchPoint")
            b = self._qi(line.GetEndPoint2(), "SketchPoint")
            if (abs(a.X - b.X) > 1e-8 and abs(a.Y - b.Y) > 1e-8
                    and math.dist(((a.X + b.X) / 2, (a.Y + b.Y) / 2), xy) < 1e-8):
                break
        else:
            raise OpFailed("rectangular profile has no construction diagonal through its center")

        sm = self.model.SketchManager
        sm.AddToDB = True
        try:
            point = self._qi(sm.CreatePoint(*xy, 0.), "SketchPoint")
        finally:
            sm.AddToDB = False
        self.model.ClearSelection2(True)
        if point is None or not segment.Select4(False, None) or not point.Select4(True, None):
            raise OpFailed("could not select the rectangle center and its diagonal")
        self.model.SketchAddConstraints("sgATMIDDLE")
        return point

    def _rectangle_side_dimension(self, sketch, dim, x, y):
        """Recover a failed line dimension using the two actual endpoints of that side."""
        if ("rect" not in self.sketch_ctx or self.sketch_ctx.get("filleted_rect")
                or dim["kind"] != "length" or dim["name"] not in ("width", "height")):
            return None
        u, v, _ = dim["pick"][0]
        span = dim["value"] / 2
        dx, dy = (span, 0) if dim["name"] == "width" else (0, span)
        a, b = [self._sk((u + sign * dx, v + sign * dy)) for sign in (-1, 1)]
        points = [self._qi(raw, "SketchPoint") for raw in sketch.GetSketchPoints2() or ()]
        self.model.ClearSelection2(True)
        for index, target in enumerate((a, b)):
            hits = [p for p in points if math.dist((p.X, p.Y), target) < 1e-8]
            if len(hits) != 1 or not hits[0].Select4(index > 0, None):
                return None
        add = self.model.AddHorizontalDimension2 if abs(a[0]-b[0]) > abs(a[1]-b[1]) else self.model.AddVerticalDimension2
        return add(x, y, 0)

    def op_dimension_profile(self, sketch: str, relations, dims, expected_linked_dimensions=None,
                             required: bool = False):
        """外形草图完全定义：按规划（sketch_plan.profile_dimension_plan）先加关系、再加驱动尺寸，
        退出草图后把含全局变量的尺寸写成方程式 "Dn@<sketch>" = <link>，并回读草图约束状态。"""
        sk = self.model.SketchManager.ActiveSketch
        if sk is None:
            raise OpFailed("no active sketch")
        toggle = self._const(["swInputDimValOnCreate"])  # 关掉"创建尺寸时弹出修改框"
        old = None
        if toggle is not None:
            old = self.sw.GetUserPreferenceToggle(toggle)
            self.sw.SetUserPreferenceToggle(toggle, False)
        problems: list[str] = []
        names: dict[str, str] = {}
        try:
            if "rect" in self.sketch_ctx and not self.sketch_ctx.get("filleted_rect"):
                self.sketch_ctx["rect_center"] = self._rectangle_center_point(sk)
            for r in relations:
                self.model.ClearSelection2(True)
                if not all(self._sketch_pick(pk, i > 0) for i, pk in enumerate(r["pick"])):
                    problems.append(f"relation {r['kind']}: pick failed")
                    continue
                self.model.SketchAddConstraints(self.SKETCH_RELATION[r["kind"]])
            for d in dims:
                self.model.ClearSelection2(True)
                if not all(self._sketch_pick(pk, i > 0) for i, pk in enumerate(d["pick"])):
                    problems.append(f"dim {d['name']}: pick failed")
                    continue
                x, y = self._sk(d["place"])
                add_dimension = {"dx": self.model.AddHorizontalDimension2, "dy": self.model.AddVerticalDimension2}
                dd = add_dimension.get(d["kind"], self.model.AddDimension2)(x, y, 0)
                if dd is None:
                    dd = self._rectangle_side_dimension(sk, d, x, y)
                if dd is None:
                    problems.append(f"dim {d['name']}: AddDimension2 returned None")
                    continue
                names[d["name"]] = str(dd.GetDimension2(0).Name)  # 尺寸值取当前几何（规划坐标即设计值）
            self.model.ClearSelection2(True)
            full = self._k("swFullyConstrained", 3)
            st = sk.GetConstrainedStatus()
            status = "fully" if st == full else f"raw:{st}"
        finally:
            if toggle is not None and old is not None:
                self.sw.SetUserPreferenceToggle(toggle, bool(old))
        self._close_sketch()  # 草图改名为计划名后才能写 "D1@SK_Base"
        mgr = self.model.GetEquationMgr()
        linked = 0
        for d in dims:
            if d.get("link") and d["name"] in names:
                if mgr.Add2(-1, f'"{names[d["name"]]}@{sketch}" = {d["link"]}', True) < 0:
                    problems.append(f"equation for {d['name']} rejected")
                else:
                    linked += 1
        if expected_linked_dimensions:
            mgr.EvaluateAll()
            for name, expected in expected_linked_dimensions.items():
                dim = self.model.Parameter(f"{names[name]}@{sketch}") if name in names else None
                if dim is None or not math.isclose(float(dim.SystemValue) / MM, expected, abs_tol=1e-5, rel_tol=0):
                    problems.append(f"linked dimension {name} did not restore {expected:g} mm")
        self.readback.setdefault("sketch_status", {})[sketch] = status
        if status != "fully":
            problems.append(f"sketch {sketch} not fully defined ({status})")
        if problems:
            raise OpFailed("; ".join(problems))
        return {"relations": len(relations), "dims": len(names), "linked": linked, "status": status}

    # ---------- 特征 ----------
    def op_extrude_boss(self, feature: str, sketch: str, depth: float, depth_equation: str | None = None,
                        verify_depth: bool = False):
        self._select_sketch(sketch)
        fm = self.model.FeatureManager
        feat = fm.FeatureExtrusion3(True, False, False, self.c.swEndCondBlind, 0, depth * MM, 0,
                                    False, False, False, False, 0, 0, False, False, False, False,
                                    True, True, True, 0, 0, False)
        if feat is None:
            raise OpFailed("FeatureExtrusion3 failed")
        feat.Name = feature
        self.features[feature] = feat
        if depth_equation:
            mgr = self.model.GetEquationMgr()
            index = mgr.Add2(-1, f'"D1@{feature}" = {depth_equation}', True)
            if verify_depth:
                if index < 0:
                    raise OpFailed(f"{feature}: extrusion depth equation rejected")
                mgr.EvaluateAll()
                dim = self.model.Parameter(f"D1@{feature}")
                if dim is None or not math.isclose(float(dim.SystemValue) / MM, depth, rel_tol=0, abs_tol=1e-5):
                    raise OpFailed(f"{feature}: driven extrusion depth does not match {depth:g} mm")
        return {"feature": feature}

    def op_extrude_cut(self, feature: str, sketch: str, end: str, depth: float, draft_deg: float = 0):
        self._select_sketch(sketch)
        fm = self.model.FeatureManager
        t1 = self.c.swEndCondThroughAll if end == "through_all" else self.c.swEndCondBlind
        if end == "mid_plane":
            t1 = self.c.swEndCondMidPlane
        feat = fm.FeatureCut4(True, False, False, t1, 0, depth * MM, 0, draft_deg > 0, False, False, False,
                              math.radians(draft_deg), 0, False, False, False, False, False, True, True, True,
                              True, False, 0, 0, False, False)
        if feat is None and end != "mid_plane":
            # 方向可能反了：反向重试
            feat = fm.FeatureCut4(True, False, True, t1, 0, depth * MM, 0, draft_deg > 0, False, False, False,
                                  math.radians(draft_deg), 0, False, False, False, False, False, True, True, True,
                                  True, False, 0, 0, False, False)
        if feat is None:
            raise OpFailed("FeatureCut4 failed (both directions)")
        feat.Name = feature
        self.features[feature] = feat
        return {"feature": feature}

    def op_verify_pocket_corners(self, feature, plan):
        from ...pocket_corners import check_corners
        from .hole_faces import _face

        try:
            walls = []
            for raw in self.features[feature].GetFaces() or ():
                face = self._qi(raw, "Face2")
                if (self._qi(face.GetFeature(), "Feature").Name == feature
                        and self._qi(face.GetSurface(), "Surface").IsCylinder()):
                    walls.append(_face(self, face))
            return check_corners(plan, walls)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise OpFailed(f"{feature}: invalid pocket corners: {exc}") from exc

    def op_revolve(self, feature: str, sketch: str, angle: float, cut: bool = False, bend=None):
        self._select_sketch(sketch)
        if bend is not None:
            from .bend_arc import measure_bend, select_axis

            if cut or not 0 < angle <= 90:
                raise OpFailed("Expected a solid bend of at most 90 degrees")
            select_axis(self, sketch, bend)
        feat = self.model.FeatureManager.FeatureRevolve2(True, True, False, cut, False, False,
                                                         self.c.swEndCondBlind, 0, math.radians(angle), 0,
                                                         False, False, 0, 0, 0, 0, 0, True, True, True)
        if feat is None:
            raise OpFailed("FeatureRevolve2 failed")
        feat.Name = feature
        self.features[feature] = feat
        return measure_bend(self, bend) if bend is not None else {}

    def _point_plane(self, feature, plane_axis, offset, planes, index):
        """Reuse a verified offset plane for cuts with the same normal."""
        plane = self._AXIS_PLANE[plane_axis]
        if abs(offset) > 1e-9:
            if offset not in planes:
                plane = f"{feature}_DrillPlane_{index}"
                flip = offset < 0
                plane_geometry = self._qi(self._make_offset_plane(plane_axis, abs(offset), plane, flip), "RefPlane")
                ref = self._qi(self.model.FeatureByPositionReverse(0), "Feature")
                if abs(plane_geometry.Transform.ArrayData[9 + plane_axis] / MM - offset) > .001:
                    self.model.ClearSelection2(True)
                    if not ref.Select2(False, 0) or not self.model.Extension.DeleteSelection2(0):
                        raise OpFailed(f"{feature}: could not correct the drill-point sketch plane")
                    plane_geometry = self._qi(self._make_offset_plane(plane_axis, abs(offset), plane, not flip), "RefPlane")
                    ref = self._qi(self.model.FeatureByPositionReverse(0), "Feature")
                    if abs(plane_geometry.Transform.ArrayData[9 + plane_axis] / MM - offset) > .001:
                        raise OpFailed(f"{feature}: drill-point sketch plane has the wrong offset")
                self.features[plane] = ref
                planes[offset] = plane
            plane = planes[offset]
        return plane

    def op_slot_points(self, feature: str, pairs, normal, diameter: float, length: float):
        """Sweep a V along the center segment, then round both ends with conical cuts."""
        self._close_sketch()
        planes = {}
        for index, (a, b) in enumerate(pairs, 1):
            axis = self._main_axis([y - x for x, y in zip(a, b, strict=True)])
            radial, = set(range(3)) - {axis, self._main_axis(normal)}
            mid = [(u + v) / 2 for u, v in zip(a, b, strict=True)]
            plane = self._point_plane(feature + "_V", axis, mid[axis], planes, index)
            name = f"{feature}_VFloor_{index}"
            sketch = f"SK_{name}"
            self.op_sketch_on_plane(sketch, plane)
            left, right = list(mid), list(mid)
            left[radial] -= diameter / 2
            right[radial] += diameter / 2
            tip = [c - length * n for c, n in zip(mid, normal, strict=True)]
            manager = self.model.SketchManager
            previous = manager.AddToDB
            manager.AddToDB = True
            try:
                self.op_sketch_polyline_3d(sketch, [left, right, tip])
            finally:
                manager.AddToDB = previous
            self._select_sketch(sketch)
            cut = self.model.FeatureManager.FeatureCut4(
                True, False, False, self.c.swEndCondMidPlane, 0, math.dist(a, b) * MM, 0,
                False, False, False, False, 0, 0, False, False, False, False,
                False, True, True, True, True, False, 0, 0, False, False)
            if cut is None:
                raise OpFailed(f"{feature}: V-bottom slot center cut failed")
            cut.Name = name
            self.features[name] = cut
        self.op_drill_points(feature, [p for pair in pairs for p in pair], normal, diameter, length)
        return {"slots": len(pairs), "tip_depth_mm": length}

    def op_drill_points(self, feature: str, bottoms, normal, diameter: float, length: float):
        """Cut the drill's conical tip beyond each cylindrical hole bottom."""
        drill_axis = self._main_axis(normal)
        plane_axis, radial_axis = sorted(set(range(3)) - {drill_axis}, reverse=True)
        self._close_sketch()
        planes = {}
        for index, bottom in enumerate(bottoms, 1):
            plane = self._point_plane(feature, plane_axis, bottom[plane_axis], planes, index)
            start = [c + .05 * n for c, n in zip(bottom, normal, strict=True)]
            point = [c - length * n for c, n in zip(bottom, normal, strict=True)]
            start_rim, bottom_rim = list(start), list(bottom)
            start_rim[radial_axis] += diameter / 2
            bottom_rim[radial_axis] += diameter / 2
            name = f"{feature}_DrillTip_{index}"
            sketch = f"SK_{name}"
            self.op_sketch_on_plane(sketch, plane)
            manager = self.model.SketchManager
            previous = manager.AddToDB
            manager.AddToDB = True
            try:
                self.op_sketch_polyline_3d(sketch, [start, start_rim, bottom_rim, point], centerline=[start, point])
            finally:
                manager.AddToDB = previous
            self.op_revolve(name, sketch, 360.0, cut=True)
        return {"count": len(bottoms), "tip_depth_mm": length}

    def _sheet_metal_allowance(self, k_factor: float):
        allowance = self._qi(self.model.FeatureManager.CreateCustomBendAllowance(), "CustomBendAllowance")
        allowance.Type = self._k("swBendAllowanceKFactor", 2)
        allowance.KFactor = k_factor
        return allowance

    def op_sheet_metal_base_flange(self, feature: str, sketch: str, thickness: float, bend_radius: float,
                                  k_factor: float, flat_stock: bool = False):
        self._select_sketch(sketch)
        # Closed plate sketches grow towards -Z by default. Flat stock uses
        # the same [0, thickness] datum as the IR's holes and edge midpoints.
        feat = self.model.FeatureManager.InsertSheetMetalBaseFlange2(
            thickness * MM, False, bend_radius * MM, 0, 0, flat_stock, 0, 0, 0, self._sheet_metal_allowance(k_factor),
            False, 0, 0, 0, 0,
            False, False, False, False)
        if feat is None:
            raise OpFailed("InsertSheetMetalBaseFlange2 failed")
        feat.Name = feature
        if flat_stock:
            from .plate import _exact_box

            raw, = self.model.GetBodies2(self._k("swSolidBody", 0), False)
            body = self._qi(raw, "Body2")
            box = [v / MM for v in _exact_box(self, body)]
            if not body.IsSheetMetal() or not (abs(box[2]) < 1e-5 and abs(box[5] - thickness) < 1e-5):
                raise OpFailed(f"flat sheet datum or thickness differs from the plan: {box}")
            return {"bounds_mm": box}
        return {}

    def op_sheet_metal_open_profile(self, feature: str, section, axis: int, width: float, thickness: float,
                                    bend_radius: float, k_factor: float, stock_segment: int, stock_z: int,
                                    expected_box):
        """Create a native base flange from an open section along the specified axis."""
        sketch = "SK_Base"
        offset = section[0][axis]
        if abs(offset) < 1e-9:
            self.op_sketch_on_plane(sketch, self._AXIS_PLANE[axis])
        else:
            flip_offset = offset < 0
            plane = self._qi(self._make_offset_plane(axis, abs(offset), "SM_SectionPlane", flip_offset), "RefPlane")
            feature_plane = self._qi(self.model.FeatureByPositionReverse(0), "Feature")
            actual = plane.Transform.ArrayData[9 + axis] / MM
            if not math.isclose(actual, offset, abs_tol=0.001):
                self.model.ClearSelection2(True)
                if not feature_plane.Select2(False, 0) or not self.model.Extension.DeleteSelection2(0):
                    raise OpFailed("could not reverse the sheet-metal section plane")
                self._make_offset_plane(axis, abs(offset), "SM_SectionPlane", not flip_offset)
                feature_plane = self._qi(self.model.FeatureByPositionReverse(0), "Feature")
            self.model.ClearSelection2(True)
            if not feature_plane.Select2(False, 0):
                raise OpFailed("could not select the sheet-metal section plane")
            self.model.SketchManager.InsertSketch(True)
            self.sketch_ctx = {"pending_name": sketch}

        manager = self.model.SketchManager
        transform = manager.ActiveSketch.ModelToSketchTransform
        def project(point):
            return self.math.CreatePoint([v * MM for v in point]).MultiplyTransform(transform).ArrayData

        points = [project(point) for point in section]
        if any(abs(p[2]) > self._EPS for p in points):
            raise OpFailed("sheet-metal profile is outside the selected section plane")
        # In sketch coordinates the default sheet material is to the right of the directed profile.
        a, b = points[stock_segment:stock_segment + 2]
        x, y, z = section[stock_segment]
        c = project((x, y, z + stock_z * thickness))
        reverse = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) > 0
        # Direction 1 extrudes along the sketch normal. The IR starts at the low side.
        flip = transform.ArrayData[axis * 3 + 2] < 0
        manager.AddToDB = True
        try:
            for start, end in zip(points, points[1:]):
                if manager.CreateLine(*start[:2], 0., *end[:2], 0.) is None:
                    raise OpFailed("could not create the sheet-metal bend profile")
        finally:
            manager.AddToDB = False
        self._select_sketch(sketch)
        feat = self.model.FeatureManager.InsertSheetMetalBaseFlange2(
            thickness * MM, reverse, bend_radius * MM, width * MM, 0., flip, 0, 0, 1,
            self._sheet_metal_allowance(k_factor), True, 0, 0., 0., 0.5, True, False, True, True)
        if feat is None:
            raise OpFailed("InsertSheetMetalBaseFlange2 could not form the open bend profile")
        feat.Name = feature
        self.features[feature] = feat
        return self.op_verify_sheet_metal_body(expected_box)

    def op_verify_sheet_metal_body(self, expected_box):
        from .plate import _exact_box

        raw, = self.model.GetBodies2(self._k("swSolidBody", 0), False)
        body = self._qi(raw, "Body2")
        box = [round(v / MM, 6) for v in _exact_box(self, body)]
        if not body.IsSheetMetal() or any(abs(a-b) > .001 for a, b in zip(box, expected_box, strict=True)):
            raise OpFailed(f"native folded body dimensions differ from the planned sheet-metal profile: {box}")
        return {"bounds_mm": box}

    def op_sheet_metal_tray_side_flanges(self, feature: str, profiles, angle: float, length: float, radius: float):
        midpoints = [tuple((a + b) / 2 for a, b in zip(profile[0], profile[1], strict=True)) for profile in profiles]
        self.op_select_edges_at(midpoints, exact=True)
        selection = self.model.SelectionManager
        edges = [self._qi(selection.GetSelectedObject6(i, -1), "Edge") for i in range(1, len(profiles) + 1)]
        if any(edge is None for edge in edges):
            raise OpFailed(f"{feature}: could not identify both tray side edges")
        radians = math.radians(angle)
        sketches = [self._tray_flange_sketch(edge, profile, radians)
                    for edge, profile in zip(edges, profiles, strict=True)]
        array = self.pythoncom.VT_ARRAY | self.pythoncom.VT_DISPATCH
        self.model.ClearSelection2(True)
        flange = self.model.FeatureManager.InsertSheetMetalEdgeFlange2(
            self.win32.VARIANT(array, edges), self.win32.VARIANT(array, sketches), self.c.swInsertEdgeFlangeUseDefaultRelief,
            radians, radius * MM, self.c.swFlangePositionTypeMaterialOutside, length * MM, 0, .5, 0., 0.,
            self.c.swFlangeDimTypeOuterVirtualSharp, None)
        if flange is None:
            raise OpFailed(f"{feature}: could not form both tray side flanges")
        flange.Name = feature
        self.features[feature] = flange
        return {"feature": flange.Name}

    def _tray_flange_sketch(self, edge, profile, angle):
        self.model.ClearSelection2(True)
        feat = self.model.InsertSketchForEdgeFlange(edge, angle, False)
        if feat is None:
            raise OpFailed("could not create the tray flange sketch plane")
        manager = self.model.SketchManager
        if manager.ActiveSketch is None:
            if not feat.Select2(False, 0):
                raise OpFailed("could not select the tray flange sketch")
            self.model.EditSketch()
        transform = manager.ActiveSketch.ModelToSketchTransform
        points = [self.math.CreatePoint([v * MM for v in p]).MultiplyTransform(transform).ArrayData for p in profile]
        if any(abs(p[2]) > self._EPS for p in points):
            raise OpFailed("tray flange profile is outside the native sketch plane")
        manager.AddToDB = True
        try:
            for a, b in zip(points, points[1:] + points[:1], strict=True):
                if manager.CreateLine(*a[:2], 0., *b[:2], 0.) is None:
                    raise OpFailed("could not draw the tray flange profile")
        finally:
            manager.AddToDB = False
        manager.InsertSketch(True)
        return feat

    def op_prepare_sheet_metal_flat_configuration(self):
        from .sheet_metal import save_flat_configuration

        result = save_flat_configuration(self)
        self.readback["sheet_metal_configurations"] = result
        return result

    def op_sheet_metal_finish_after_flattening(self, feature: str, flat_box, thickness: float):
        from .sheet_metal import keep_finish_in_formed_configuration

        return keep_finish_in_formed_configuration(self, feature, flat_box, thickness)

    def op_sheet_metal_edge_flange(self, feature: str, edge: str, edge_point, length: float, angle: float,
                                   radius: float, direction: str = "up", expect_z=None,
                                   length_type: str = "outer_virtual_sharp"):
        """边线法兰：按底板边线中点（resolve 给出，向上翻取顶面边、向下翻取底面边）选边 →
        IFeatureManager.InsertSheetMetalEdgeFlange2（材料在内：底板外形即零件外形；长度 = 外部虚拟交点高度）。"""
        self._close_sketch()
        self.model.ClearSelection2(True)
        x, y, z = (v * MM for v in edge_point)
        if not self.model.Extension.SelectByID2("", "EDGE", x, y, z, False, 0, None, 0):
            raise OpFailed(f"edge flange {feature}: no edge at {edge_point}（{edge} 边）")
        e = self.model.SelectionManager.GetSelectedObject6(1, -1)
        if e is None:
            raise OpFailed(f"edge flange {feature}: selected edge object unavailable")
        pos = self._const(["swFlangePositionTypeMaterialInside"])
        if pos is None:
            raise OpFailed("constant swFlangePositionTypeMaterialInside not found in type library")
        opts = sum(v for v in (self._const(["swInsertEdgeFlangeUseDefaultRelief"]),) if v is not None)
        arr = self.pythoncom.VT_ARRAY | self.pythoncom.VT_DISPATCH
        edges = self.win32.VARIANT(arr, [e])
        sketches = self.win32.VARIANT(arr, [None])  # TODO(实机核对): 无自定义轮廓时传 [None] 还是 Nothing
        self.model.ClearSelection2(True)
        # TODO(实机核对): 14 个实参（FlangeEdges, SketchFeats, Options, Angle, Radius, BendPosition, Length,
        #   ReliefType, ReliefRatio, ReliefWidth, ReliefDepth, ReliefTearType, CustomBendAllowance, ByRef Errors）
        res = self.model.FeatureManager.InsertSheetMetalEdgeFlange2(
            edges, sketches, opts, math.radians(angle), radius * MM, pos, length * MM, 0, 0.5, 0.0, 0.0, 0, None, 0)
        feat, err = (res[0], res[-1]) if isinstance(res, tuple) else (res, None)
        if feat is None:
            raise OpFailed(f"InsertSheetMetalEdgeFlange2 failed for {edge} edge (errors={err})")
        feat.Name = feature
        self.features[feature] = feat
        # TODO(实机核对): 长度类型（外部虚拟交点）按 SW 默认；不是时经 feat.GetDefinition() 的 IEdgeFlangeFeatureData 设置
        return {"feature": feature, "edge": edge, "length_type": length_type}

    def op_verify_port_body(self, volume_mm3, center_mm):
        """Stop before saving a split, incomplete or displaced reconstruction."""
        part = self._qi(self.model, "PartDoc")
        bodies = part.GetBodies2(self._k("swSolidBody", 0), False) or ()
        if len(bodies) != 1:
            raise OpFailed("expected one port body")
        props = self._qi(bodies[0], "Body2").GetMassProperties(1.)
        if not props or len(props) < 4:
            raise OpFailed("missing port body measurements")
        volume = float(props[3])*1e9
        center = [float(v)*1000 for v in props[:3]]
        if (not all(map(math.isfinite, [volume, volume_mm3, *center, *center_mm]))
                or volume <= 0 or volume_mm3 <= 0 or abs(volume-volume_mm3) > volume_mm3*1e-5
                or math.dist(center, center_mm) > .001):
            raise OpFailed("port volume or centroid mismatch")
        result = dict(volume_mm3=volume, center_mm=center)
        self.readback["port_body"] = result
        return result

    def op_check_body_extent(self, axis: str, expect, tol: float = 0.05):
        """建模后核对实体包围盒在某轴上的范围（mm），用于发现翻边方向/长度类型与规划不一致。"""
        bodies = self.model.GetBodies2(self._k("swSolidBody", 0), False)
        if not bodies:
            raise OpFailed("no solid body")
        box = bodies[0].GetBodyBox()
        i = "xyz".index(axis)
        got = (round(box[i] / MM, 3), round(box[i + 3] / MM, 3))
        self.readback.setdefault("extent", {})[axis] = got
        if abs(got[0] - expect[0]) > tol or abs(got[1] - expect[1]) > tol:
            raise OpFailed(f"{axis} 向范围 {got} 与规划 {tuple(expect)} 不符：检查翻边方向（上/下）与长度类型")
        return {"extent": got}

    def op_hole_wizard(self, **kw):
        raise OpFailed("hole_wizard: 需实机核对 HoleWizard5 GB 标准参数表；请用 holes_via='cut'")

    def op_cosmetic_thread(self, feature: str, size: str, depth: float | None, edge_pts=None, diameter=None,
                           external: bool = False, tol: str | None = None, exact_rim: bool = False):
        """装饰螺纹：先选中孔口（或轴段端部）圆边，再 FeatureManager.InsertCosmeticThread3。
        edge_pts 为圆边上的模型坐标点列表，单位 mm。自定义标注字串保留规格中的螺纹公差带。"""
        self._close_sketch()
        if not edge_pts:
            raise OpFailed("cosmetic thread: no edge points given")
        if diameter is None:
            m = re.match(r"[Mm](\d+(?:\.\d+)?)", size or "")
            if not m:
                raise OpFailed(f"cosmetic thread: cannot parse nominal diameter from {size!r}")
            diameter = float(m.group(1))
        end_cond = self._k("swEndConditionBlind", 0) if depth is not None else self._k("swEndConditionThrough", 2)
        standard = self._k("swStandardType_StandardNone", -2)
        note = f"{size}-{tol or ('6g' if external else '6H')}"
        fm = self.model.FeatureManager
        done = 0
        # A cosmetic annotation does not cut the body. Keep the references local
        # to this feature and validate each live selection before inserting.
        if exact_rim:
            self.model.ClearSelection2(True)
            self.readback.pop("selected_edges", None)
            rims = self._exact_edges(edge_pts, True, 0)
            if not all(self._qi(self._qi(raw, "Edge").GetCurve(), "Curve").IsCircle() for raw in rims):
                raise OpFailed(f"{feature}: expected circular hole rims")
        for i, pt in enumerate(edge_pts):
            self.model.ClearSelection2(True)
            if exact_rim:
                try:
                    if not self._qi(rims[i], "Entity").Select4(False, None):
                        raise OpFailed(f"{feature}[{i}]: could not select the exact rim")
                    edge = self._qi(self.model.SelectionManager.GetSelectedObject6(1, -1), "Edge")
                    target = tuple(x * MM for x in pt)
                    hit = edge.GetClosestPointOn(*target)
                    if (not hit or len(hit) < 3 or not math.dist(hit[:3], target) <= self._EPS
                            or not self._qi(edge.GetCurve(), "Curve").IsCircle()):
                        raise OpFailed(f"{feature}[{i}]: expected a circular hole rim at {pt}")
                except Exception:
                    self.model.ClearSelection2(True)
                    raise
            elif not self.model.Extension.SelectByID2("", "EDGE", pt[0] * MM, pt[1] * MM, pt[2] * MM, False, 0, None, 0):
                self.readback.setdefault("cosmetic_thread_errors", []).append(f"{feature}[{i}]: edge not found")
                continue
            feat = fm.InsertCosmeticThread3(standard, "", "", diameter * MM, end_cond, (depth or 0.0) * MM, note)
            if feat is None:
                self.readback.setdefault("cosmetic_thread_errors", []).append(f"{feature}[{i}]: InsertCosmeticThread3 returned None")
                continue
            try:
                feat.Name = f"{feature}_CT{i + 1}"
            except Exception:  # noqa: BLE001
                pass
            done += 1
        self.model.ClearSelection2(True)
        self.readback["cosmetic_threads"] = self.readback.get("cosmetic_threads", 0) + done
        if exact_rim and done != len(edge_pts):
            raise OpFailed(f"cosmetic thread {feature}: created {done} of {len(edge_pts)}")
        if done == 0:
            raise OpFailed(f"cosmetic thread {feature}: no thread created")
        return {"count": done}

    # ---- 边选择：按拓扑/几何规则枚举边（outer_vertical / top_outer / bottom_outer） ----
    _EPS = 1e-6  # 米

    def _body_edges_for_rule(self, rule: str, stock_corners=None, stock_thickness=None) -> list:
        bodies = self.model.GetBodies2(self._k("swSolidBody", 0), False)
        if not bodies:
            raise OpFailed("no solid body")
        body = self._qi(bodies[0], "Body2")
        box = body.GetBodyBox()
        zmin, zmax = box[2], box[5]
        eps = self._EPS

        def pt(v):
            return tuple(self._qi(v, "Vertex").GetPoint())

        def planar_outer_loop_edges(z):
            result = []
            for raw_face in body.GetFaces() or ():
                face = self._qi(raw_face, "Face2")
                if abs(face.Normal[2]) <= 0.999:
                    continue
                bounds = face.GetBox()
                if abs(bounds[2] - z) < eps and abs(bounds[5] - z) < eps:
                    for raw_loop in face.GetLoops() or ():
                        loop = self._qi(raw_loop, "Loop2")
                        if loop.IsOuter():
                            result.extend(self._qi(edge, "Edge") for edge in loop.GetEdges() or ())
            return result

        if rule == "top_outer":
            return planar_outer_loop_edges(zmax)
        if rule == "bottom_outer":
            return planar_outer_loop_edges(zmin)
        if rule == "outer_vertical":
            if stock_corners:
                corners = {(round(x * MM / eps), round(y * MM / eps)) for x, y in stock_corners}
            else:
                corners = set()
                for edge in planar_outer_loop_edges(zmax):
                    for vertex in (edge.GetStartVertex(), edge.GetEndVertex()):
                        if vertex is not None:
                            x, y, _ = pt(vertex)
                            corners.add((round(x / eps), round(y / eps)))
            matched = {}
            for raw_face in body.GetFaces() or ():
                face = self._qi(raw_face, "Face2")
                if abs(face.Normal[2]) > 0.001:
                    continue
                for raw_edge in face.GetEdges() or ():
                    edge = self._qi(raw_edge, "Edge")
                    start, end = edge.GetStartVertex(), edge.GetEndVertex()
                    if start is None or end is None:
                        continue
                    a, b = pt(start), pt(end)
                    if abs(a[0] - b[0]) > eps or abs(a[1] - b[1]) > eps or abs(a[2] - b[2]) < eps:
                        continue
                    if stock_thickness is not None and (abs(min(a[2], b[2])) > eps or
                                                       abs(max(a[2], b[2]) - stock_thickness * MM) > eps):
                        continue
                    key = (round(a[0] / eps), round(a[1] / eps))
                    if key in corners:
                        matched.setdefault(key, edge)
            if stock_corners and matched.keys() != corners:
                raise OpFailed(f"matched {len(matched)} of {len(corners)} stock corner edges")
            return list(matched.values())
        raise OpFailed(f"unknown edge rule {rule!r}")

    def op_select_edges(self, rule: str, stock_corners=None, stock_thickness=None):
        self._close_sketch()
        edges = self._body_edges_for_rule(rule, stock_corners, stock_thickness)
        if not edges:
            raise OpFailed(f"no edges matched rule {rule!r}")
        self.model.ClearSelection2(True)
        n = 0
        for e in edges:
            if self._qi(e, "Entity").Select4(n > 0, None):
                n += 1
        if n != len(edges):
            self.model.ClearSelection2(True)
            raise OpFailed(f"selected {n} of {len(edges)} edges for rule {rule!r}")
        self.readback.setdefault("selected_edges", {})[rule] = n
        return {"count": n}

    def _exact_edges(self, points, allow_circles, arc_count):
        """Resolve an entire set against one body before any selection is changed."""
        bodies = self.model.GetBodies2(self._k("swSolidBody", 0), False) or ()
        if len(bodies) != 1:
            raise OpFailed("exact edge selection needs a single solid body")
        body = self._qi(bodies[0], "Body2")
        midpoints, circles = [], []
        for raw in body.GetEdges() or ():
            edge = self._qi(raw, "Edge")
            curve = self._qi(edge.GetCurve(), "Curve")
            if not curve.IsLine():
                if (allow_circles or arc_count) and curve.IsCircle():
                    circles.append((raw, edge))
                continue
            start, end = edge.GetStartVertex(), edge.GetEndVertex()
            if start is not None and end is not None:
                a, b = (self._qi(vertex, "Vertex").GetPoint() for vertex in (start, end))
                midpoints.append((tuple((x + y) / 2 for x, y in zip(a, b, strict=True)), raw))
        selected = []
        for i, point in enumerate(points):
            arc_only = i >= len(points) - arc_count
            target = tuple(coordinate * MM for coordinate in point)
            matches = [] if arc_only else [edge for midpoint, edge in midpoints if math.dist(midpoint, target) <= self._EPS]
            for raw, edge in (circles if arc_only or allow_circles else ()):
                hit = edge.GetClosestPointOn(*target)
                if hit and len(hit) >= 3 and math.dist(hit[:3], target) <= self._EPS:
                    if arc_only:
                        for vertex in (edge.GetStartVertex(), edge.GetEndVertex()):
                            if vertex is not None and math.dist(self._qi(vertex, "Vertex").GetPoint(), target) <= self._EPS:
                                raise OpFailed(f"choose an interior point on the circular edge at {point}")
                    matches.append(raw)
            if len(matches) != 1:
                kind = "straight midpoint or circular edge" if allow_circles else "straight edge with midpoint"
                if arc_only:
                    kind = "circular edge"
                raise OpFailed(f"expected one {kind} at {point}, got {len(matches)}")
            if any(matches[0] is edge for edge in selected):
                raise OpFailed(f"duplicate edge selected at {point}")
            selected.append(matches[0])
        return selected

    def op_select_edges_at(self, points, exact: bool = False, required: bool = False,
                           allow_circles: bool = False, arc_count: int = 0):
        """按模型坐标点（mm）逐个选边（追加选择），供随后的 fillet/chamfer 使用。"""
        self._close_sketch()
        self.model.ClearSelection2(True)
        self.readback.pop("selected_edges", None)
        if type(arc_count) is not int or not 0 <= arc_count <= len(points) or (arc_count and (not exact or allow_circles)):
            raise OpFailed("circular edge targets require explicit exact selection")
        if exact:
            selected = SwExecutor._exact_edges(self, points, allow_circles, arc_count)
            for index, edge in enumerate(selected):
                if not self._qi(edge, "Entity").Select4(bool(index), None):
                    self.model.ClearSelection2(True)
                    raise OpFailed(f"could not select the exact edge at {points[index]}")
            self.readback.setdefault("selected_edges", {})["points"] = len(selected)
            return {"count": len(selected), "requested": len(points)}
        n = 0
        for x, y, z in points:
            if self.model.Extension.SelectByID2("", "EDGE", x * MM, y * MM, z * MM, n > 0, 0, None, 0):
                n += 1
        if n == 0:
            raise OpFailed(f"no edge at {points}")
        self.readback.setdefault("selected_edges", {})["points"] = n
        return {"count": n, "requested": len(points)}

    def op_fillet(self, feature: str, size: float, required: bool = False):
        """对 select_edges 选中的边倒圆角。FeatureFillet3 实参个数见 WINDOWS_TEST 待核对项。"""
        if not self.readback.get("selected_edges"):
            raise OpFailed("skipped (edges not selected)")
        r = size * MM
        feat = self.model.FeatureManager.FeatureFillet3(195, r, r, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        return self._finish_edge_feature(feat, feature, "FeatureFillet3")

    def op_chamfer(self, feature: str, size: float, required: bool = False):
        """对选中边倒等距 C 角：InsertFeatureChamfer(Options, Type, Width, Angle, OtherDist, V1, V2, V3)。"""
        if not self.readback.get("selected_edges"):
            raise OpFailed("skipped (edges not selected)")
        d = size * MM
        ctype = self._k("swChamferAngleDistance", 1)
        feat = self.model.FeatureManager.InsertFeatureChamfer(0, ctype, d, math.pi / 4, 0.0, 0.0, 0.0, 0.0)
        return self._finish_edge_feature(feat, feature, "InsertFeatureChamfer")

    def _finish_edge_feature(self, feat, name: str, api: str):
        self.readback.pop("selected_edges", None)  # 选择已被消耗
        self.model.ClearSelection2(True)
        if feat is None:
            raise OpFailed(f"{api} failed")
        feat.Name = name
        self.features[name] = feat
        return {}

    def op_coordinate_system(self, feature: str, origin, rotate_deg):
        self._close_sketch()
        fm = self.model.FeatureManager
        o = [v * MM for v in origin]
        r = [math.radians(v) for v in rotate_deg]
        feat = fm.CreateCoordinateSystemUsingNumericalValues(True, o[0], o[1], o[2], True, r[0], r[1], r[2])
        if feat is None:
            raise OpFailed("CreateCoordinateSystemUsingNumericalValues failed")
        feat.Name = feature
        self.features[feature] = feat
        self._preview_refs[feature] = "CoordSys"
        return {}

    # ---- 命名基准：平面 / 轴 / 点（供装配配合引用） ----
    _AXIS_PLANE = {0: "Right Plane", 1: "Top Plane", 2: "Front Plane"}  # 法向轴 → 默认基准面

    @staticmethod
    def _main_axis(vec) -> int:
        """轴对齐向量 → 轴号；非轴对齐抛 OpFailed。"""
        i = max(range(3), key=lambda k: abs(vec[k]))
        if abs(vec[i]) < 0.999 * math.sqrt(sum(c * c for c in vec)):
            raise OpFailed(f"only axis-aligned directions supported in v0: {list(vec)}")
        return i

    def _make_offset_plane(self, axis: int, offset_mm: float, name: str, flip: bool = False):
        """由默认基准面偏移出新基准面（偏移为 0 时用重合约束）。约束枚举按名称查，失败用帮助里的数值。"""
        self.model.ClearSelection2(True)
        if not self._ref_planes()[self._AXIS_PLANE[axis]].Select2(False, 0):
            raise OpFailed(f"could not select {self._AXIS_PLANE[axis]}")
        if abs(offset_mm) < 1e-9:
            cons, dist = self._k("swRefPlaneReferenceConstraint_Coincident", 2), 0.0
        else:
            cons, dist = self._k("swRefPlaneReferenceConstraint_Distance", 8), offset_mm * MM
            if flip:
                cons |= self._k("swRefPlaneReferenceConstraint_OptionFlip", 256)
        feat = self.model.FeatureManager.InsertRefPlane(cons, dist, 0, 0, 0, 0)
        if feat is None:
            raise OpFailed("InsertRefPlane failed")
        feat.Name = name
        self.features[name] = feat
        self._preview_refs[name] = "RefPlane"
        return feat

    def op_ref_plane_coincident(self, feature: str, point, normal):
        self._close_sketch()
        axis = self._main_axis(normal)
        self._make_offset_plane(axis, point[axis], feature)
        self.model.ClearSelection2(True)
        self.readback.setdefault("named_refs", []).append(feature)
        return {}

    def op_shaft_end_plane(self, feature: str, z_mm: float, inner_mm: float, outer_mm: float):
        """Attach the assembly datum to the actual terminal annulus."""
        self._close_sketch()
        self.model.ClearSelection2(True)
        radius = (inner_mm + outer_mm) / 2 * MM
        tolerance = min(0.2, (outer_mm - inner_mm) / 4) * MM
        try:
            if not self.model.Extension.SelectByRay(radius, 0., (z_mm + 0.5) * MM, 0., 0., -1., tolerance,
                                                     self.c.swSelFACES, False, 0, 0):
                raise OpFailed(f"SolidWorks could not select the shaft end face for {feature}")
            coincident = self._k("swRefPlaneReferenceConstraint_Coincident", 2)
            datum = self.model.FeatureManager.InsertRefPlane(coincident, 0., 0, 0., 0, 0.)
            if datum is None:
                raise OpFailed(f"SolidWorks could not attach {feature} to the shaft end")
            datum.Name = feature
            self.features[feature] = datum
            self._preview_refs[feature] = "RefPlane"
        finally:
            self.model.ClearSelection2(True)
        return {"feature": feature}

    def op_ref_axis(self, feature: str, point, direction):
        """过 point、沿 direction 的基准轴：优先选中该处圆柱面（孔壁）取其轴；
        取不到时用过该点的两个辅助偏移面求交。"""
        self._close_sketch()
        axis = self._main_axis(direction)
        perp = [k for k in range(3) if k != axis]
        created = False
        # 1) 孔壁圆柱面：从孔内沿轴向微移的点向垂直方向射线，命中圆柱面
        self.model.ClearSelection2(True)
        d = [0.0, 0.0, 0.0]
        d[perp[0]] = 1.0
        p = [v * MM for v in point]
        p[axis] -= 0.0001 * (1 if direction[axis] > 0 else -1)  # 微入孔内约 0.1mm
        if self.model.Extension.SelectByRay(p[0], p[1], p[2], d[0], d[1], d[2], 0.0005, self.c.swSelFACES, False, 0, 0):
            created = self.model.InsertAxis2(True)
        if not created:
            # 2) 两个垂直于 perp 的辅助面求交
            a1 = self._make_offset_plane(perp[0], point[perp[0]], f"{feature}_aux1")
            a2 = self._make_offset_plane(perp[1], point[perp[1]], f"{feature}_aux2")
            self.model.ClearSelection2(True)
            a1.Select2(False, 0)
            a2.Select2(True, 0)
            created = self.model.InsertAxis2(True)
        self.model.ClearSelection2(True)
        if not created:
            raise OpFailed("InsertAxis2 failed")
        feat = self._qi(self.model.FeatureByPositionReverse(0), "Feature")
        if feat is None or feat.GetTypeName2() != "RefAxis":
            raise OpFailed(f"SolidWorks did not return the new reference axis for {feature}")
        feat.Name = feature
        self.features[feature] = feat
        self.readback.setdefault("named_refs", []).append(feature)
        return {}

    def op_ref_point(self, feature: str, point):
        """基准点：三个辅助偏移面的交点（InsertReferencePoint 交叉类型）；失败退回 3D 草图点并改名。"""
        self._close_sketch()
        feat = None
        try:
            planes = [self._make_offset_plane(k, point[k], f"{feature}_aux{k + 1}") for k in range(3)]
            self.model.ClearSelection2(True)
            for i, pl in enumerate(planes):
                pl.Select2(i > 0, 0)
            ptype = self._k("swRefPointIntersection", 4)
            feat = self.model.FeatureManager.InsertReferencePoint(ptype, 0, 0.0, 1)
        except OpFailed:
            feat = None
        if feat is None:
            sm = self.model.SketchManager
            self.model.ClearSelection2(True)
            sm.Insert3DSketch(True)
            sm.CreatePoint(point[0] * MM, point[1] * MM, point[2] * MM)
            sm.Insert3DSketch(True)
            feat = self.model.FeatureByPositionReverse(0)
            self.readback.setdefault("named_ref_fallback", []).append(feature)
        if feat is None:
            raise OpFailed("reference point failed")
        feat.Name = feature
        self.features[feature] = feat
        self.model.ClearSelection2(True)
        self.readback.setdefault("named_refs", []).append(feature)
        return {}

    # ---------- 校验 ----------
    def op_rebuild(self, force: bool = True):
        self._close_sketch()
        if not self.model.ForceRebuild3(False):
            readback = []
            try:
                manager = self.model.GetEquationMgr()
                if manager.GetCount():
                    manager.EvaluateAll()
                    if self.model.ForceRebuild3(False):
                        return {"ok": True, "equations_rebuilt": True}
                for index in range(manager.GetCount()):
                    equation = manager.Equation(index)
                    value = manager.Value(index)
                    readback.append({"equation": equation, "value": value, "status": manager.Status})
            except (AttributeError, TypeError, getattr(self.pythoncom, "com_error", OSError)):
                pass
            try:
                self.op_collect_feature_errors()
            except OpFailed as exc:
                raise OpFailed(f"{exc}; equation readback: {readback}") from exc
            raise OpFailed(f"ForceRebuild3 failed, warnings: {self.readback['feature_warnings']}, equations: {readback}")
        return {"ok": True}

    def op_collect_feature_errors(self):
        errors, warnings = [], []
        f = self.model.FirstFeature()
        while f is not None:
            try:
                code, is_warn = f.GetErrorCode2()
            except Exception:  # noqa: BLE001
                code, is_warn = 0, False
            if code:
                (warnings if is_warn else errors).append({"feature": f.Name, "code": int(code)})
            f = f.GetNextFeature()
        self.readback["feature_errors"] = errors
        self.readback["feature_warnings"] = warnings
        if errors:
            raise OpFailed(f"feature errors: {errors}")
        return {"warnings": warnings}

    def op_measure_mass(self, expect_kg: float | None = None, expect_density_kg_m3: float | None = None,
                        expect_material: str | None = None, mapped_grade: str | None = None):
        mp = self.model.Extension.CreateMassProperty()
        mass = float(mp.Mass)
        measured = {"mass_kg": mass}
        if expect_density_kg_m3 is not None or mapped_grade is not None:
            volume = float(mp.Volume)
            density = mass / volume if volume > 0 else math.nan
            if not math.isfinite(density) or density <= 0 or not math.isfinite(volume * 1e9):
                raise OpFailed("invalid native mass or solid volume")
            material, database = self.model.GetMaterialPropertyName2("", "")
            if mapped_grade is not None:
                _, mapped = self.material_map.get(mapped_grade, ("SOLIDWORKS Materials", mapped_grade))
                if (expect_density_kg_m3 is not None or not material
                        or material not in (mapped, SW_ZH_CN_MATERIALS.get(mapped))):
                    raise OpFailed(f"expected material mapping {mapped_grade} to {mapped!r}, read {material!r}")
                measured["mapped_grade"] = mapped_grade
            elif material != expect_material or not math.isclose(density, expect_density_kg_m3, rel_tol=1e-8):
                raise OpFailed(f"expected {expect_material} at {expect_density_kg_m3:g} kg/m³, "
                               f"read {material!r} at {density:g} kg/m³")
            measured.update(density_kg_m3=density, material=material, volume_mm3=volume * 1e9,
                            override_mass=getattr(mp, "OverrideMass", None),
                            material_database=PureWindowsPath(database or "").name)
        box = self.model.GetPartBox(True)
        measured["bbox_mm"] = [round((box[i + 3] - box[i]) / MM, 3) for i in range(3)] if box else None
        self.readback.update(measured)
        return {**measured, "expect_kg": expect_kg}

    def _interference_location(self, hit, volume):
        com_error = getattr(self.pythoncom, "com_error", TypeError)
        try:
            body = hit.GetInterferenceBody
            if callable(body) and not hasattr(body, "_oleobj_"):
                body = body()
            body = self._qi(body, "Body2")
            if body is None:
                return None
            properties = body.GetMassProperties(1.0)
            bounds = body.GetBodyBox()
            if not properties or len(properties) < 4 or not bounds or len(bounds) != 6:
                return None
            x, y, z, body_volume = map(float, properties[:4])
            center_mm = [coordinate / MM for coordinate in (x, y, z)]
            bounds_mm = [float(coordinate) / MM for coordinate in bounds]
        except (AttributeError, TypeError, ValueError, com_error):
            return None
        if body_volume <= 0 or not math.isclose(body_volume / MM ** 3, volume, rel_tol=1e-4, abs_tol=1e-6):
            return None
        if not all(math.isfinite(value) for value in center_mm + bounds_mm):
            return None
        if any(lo > point or point > hi for lo, point, hi in zip(bounds_mm[:3], center_mm, bounds_mm[3:], strict=True)):
            return None
        return {"centroid_mm": center_mm, "body_box_mm": bounds_mm}

    def measure_interferences(self, *, locate=False):
        from .interference_check import recheck_possible_interference

        mgr = self._qi(self.model, "AssemblyDoc").InterferenceDetectionManager
        confirmed, unconfirmed = [], []
        rechecks = []
        try:
            mgr.TreatCoincidenceAsInterference = False
            mgr.IncludeMultibodyPartInterferences = False
            mgr.TreatSubAssembliesAsComponents = False
            mgr.IgnoreHiddenBodies = False
            mgr.ShowIgnoredInterferences = True
            for raw in mgr.GetInterferences() or ():
                hit = self._qi(raw, "Interference") if locate else raw
                components = tuple(hit.Components)
                names = [c.Name2 for c in components]
                volume = float(hit.Volume) / MM ** 3
                if len(set(names)) < 2 or any(not name for name in names) or not math.isfinite(volume) or volume < 0:
                    raise OpFailed("SolidWorks returned an invalid interference result")
                possible = hit.IsPossibleInterference
                row = {"components": names, "volume_mm3": volume}
                if locate and not possible and volume > 0 and (location := self._interference_location(hit, volume)):
                    row["location"] = location
                if locate and possible:
                    rechecks.append((row, components))
                (unconfirmed if possible else confirmed).append(row)
        finally:
            mgr.Done()
        for row, components in rechecks:
            row["solid_recheck"] = recheck_possible_interference(self, components)
        return {"interferences": confirmed, "unconfirmed_interferences": unconfirmed}

    def op_interference_check(self):
        measurement = self.measure_interferences()
        # A fillet grazing a bore can remove far less than 0.05 mm³.
        res = [row for rows in measurement.values() for row in rows]
        self.readback["interferences"] = res
        return {"count": len(res)}

    # ---------- 装配 ----------
    def op_add_component(self, instance: str, transform, file: str | None = None, library: str | None = None,
                         query: str = "", library_root: str = "", out_name: str = "", configuration: str | None = None):
        if library:
            file = self._library_instance(library, query, library_root, out_name)
        options = self.c.swOpenDocOptions_Silent | (self.c.swOpenDocOptions_ReadOnly if configuration else 0)
        doc = self.sw.OpenDoc6(file, self._doctype(file), options, configuration or "", 0, 0)
        if isinstance(doc, tuple):
            doc = doc[0]
        if doc is None:
            raise OpFailed(f"cannot open component {file}")
        if configuration:
            opened = doc.GetPathName()
            if not opened or Path(opened).resolve() != Path(file).resolve():
                raise OpFailed(f"SolidWorks opened a different part for {instance}: {opened!r}")
        self.sw.ActivateDoc3(self.model.GetTitle(), False, 0, 0)
        t = transform
        comp = self.model.AddComponent5(file, self.c.swAddComponentConfigOptions_CurrentSelectedConfig, "",
                                        bool(configuration), configuration or "",
                                        t[0][3] * MM, t[1][3] * MM, t[2][3] * MM)
        if comp is None:
            raise OpFailed(f"AddComponent5 failed for {file}")
        if comp.IsFixed():
            self.model.ClearSelection2(True)
            try:
                if not comp.Select4(False, None, False):
                    raise OpFailed(f"cannot select automatically fixed component {instance}")
                self.model.UnfixComponent()
                if comp.IsFixed():
                    raise OpFailed(f"cannot float automatically fixed component {instance}")
            finally:
                self.model.ClearSelection2(True)
        comp.Transform2 = self.math.CreateTransform(_assembly_transform_data(t))
        self.features[instance] = comp
        return {"component": comp.Name2}

    def op_verify_workspace_components(self, components):
        from .workspace_subassembly import verify_members

        if any("members" in expected for expected in components.values()):
            assembly = self._qi(self.model, "AssemblyDoc")
            if assembly.GetLightWeightComponentCount():
                assembly.ResolveAllLightWeightComponents(False)
        checked_files = {}
        for instance, expected in components.items():
            component = self.features[instance]
            doc = self._qi(component.GetModelDoc2(), "ModelDoc2")
            path = doc.GetPathName() if doc is not None else ""
            if not path or Path(path).resolve() != Path(expected["file"]).resolve():
                raise OpFailed(f"workspace component {instance} did not load the specified native file")
            if digest := expected.get("sha256"):
                if doc.GetSaveFlag():
                    raise OpFailed(f"workspace component {instance} has unsaved changes")
                source = Path(path).resolve()
                if source not in checked_files:
                    try:
                        with source.open("rb") as stream:
                            checked_files[source] = hashlib.file_digest(stream, "sha256").hexdigest()
                    except OSError as exc:
                        raise OpFailed(f"cannot verify workspace component {instance}") from exc
                if checked_files[source] != digest:
                    raise OpFailed(f"workspace component {instance} differs from the planned file")
            if component.ReferencedConfiguration != expected["configuration"]:
                raise OpFailed(f"workspace component {instance} did not load the measured configuration")
            if not self._matches_assembly_transform(component, _assembly_transform_data(expected["transform"])):
                raise OpFailed(f"workspace component {instance} moved from its planned assembly placement")
            if members := expected.get("members"):
                verify_members(self, Path(path), component, members)

    def _saved_placement_checks(self, top, offsets, fixed):
        by_id = {int(comp.GetID()): comp for comp in top.values()}
        if len(by_id) != len(top):
            raise OpFailed("duplicate saved SolidWorks component IDs")
        for instance in fixed:
            if not self.features[instance].IsFixed():
                raise OpFailed(f"saved workspace anchor {instance} is no longer fixed")
        verified = {}
        for instance, definition in offsets.items():
            comp = self.features[instance]
            if comp.IsFixed():
                raise OpFailed(f"saved editable component {instance} became fixed")
            name = definition["name"]
            feature_id, driver = self.placement_datum_identity(name, verify_frame=definition["frame"])
            datum = self.model.FeatureByName(name)
            if datum is None or int(datum.GetID()) != feature_id:
                raise OpFailed(f"saved coordinate system {name} changed during verification")
            peers = self._placement_mate_peers(comp, by_id, datum)
            verified[instance] = dict(datum=name, datum_id=feature_id, sketch_id=driver[0],
                                      point_ids=list(driver[1]), peer_ids=peers, mate="coordinate", fixed=False)
        return {"editable": verified, "fixed": list(fixed)}

    def op_reopen_verify_workspace_components(self, components, offsets=None, fixed=(), complete_fixed=False):
        self.readback.pop("saved_workspace_occurrences", None)
        source = str(self.saved_path)
        names = {instance: str(self.features[instance].Name2 or "") for instance in components}
        if complete_fixed and (offsets or set(fixed) != set(components) or not all(n.strip() for n in names.values())
                               or len({n.casefold() for n in names.values()}) != len(names)):
            raise OpFailed("fixed workspace assembly has ambiguous planned occurrences")
        self.op_close_document()
        if self.sw.GetOpenDocumentByName(source) is not None:
            raise OpFailed("SolidWorks did not close the new assembly before verifying its saved occurrences")
        self.op_open_document(source, readonly=True, resolve_lightweight=True)
        assembly = self._qi(self.model, "AssemblyDoc")
        members = tuple(assembly.GetComponents(True) or ())
        top = {str(raw.Name2): raw for raw in members}
        # Mixed assemblies only enumerate the file-backed subset in components.
        # In a fully fixed workspace trial, the saved top level must be a bijection.
        if complete_fixed and (len(members) != len(names) or set(top) != set(names.values())):
            raise OpFailed("saved fixed workspace assembly differs from the planned occurrence list")
        for instance, name in names.items():
            if name not in top:
                raise OpFailed(f"saved SolidWorks assembly lost workspace occurrence {name}")
            self.features[instance] = self._qi(top[name], "Component2")
            if complete_fixed and self.features[instance].IsSuppressed() is not False:
                raise OpFailed(f"saved workspace occurrence {name} is suppressed or its state is unknown")
        self.op_verify_workspace_components(components)
        evidence = {"occurrences": names, "nested_members": sum(len(row.get("members", ())) for row in components.values())}
        if complete_fixed:
            evidence["complete_fixed_count"] = len(members)
        if offsets or fixed:
            evidence["placements"] = self._saved_placement_checks(top, offsets or {}, fixed)
        versions = {i: {"sha256": item["sha256"], "configuration": item["configuration"]}
                    for i, item in components.items() if "sha256" in item}
        if versions:
            evidence["verified_versions"] = versions
        self.readback["saved_workspace_occurrences"] = evidence
        return evidence

    def op_measure_workspace_assembly_bounds(self):
        from .workspace_subassembly import read_members, solid_bounds

        root = self._qi(self.model, "AssemblyDoc")
        _, leaves = read_members(self, self.out_dir, root.GetComponents(True))
        self.readback["bbox_bounds_mm"] = [edge for interval in solid_bounds(self, leaves) for edge in interval]
        return {"bbox_bounds_mm": self.readback["bbox_bounds_mm"]}

    def _doctype(self, file: str):
        ext = Path(file).suffix.upper()
        return self.c.swDocPART if ext == ".SLDPRT" else self.c.swDocASSEMBLY

    def _library_instance(self, code: str, query: str, root: str, out_name: str) -> str:
        from urllib.parse import parse_qsl

        src = Path(root) / f"{code}.SLDPRT"
        if not src.exists():
            raise OpFailed(f"library file {src} missing；标准件库需提供带 CS_ 基准的模型")
        params = dict(parse_qsl(query))
        if not params:
            return str(src)
        doc = self.sw.OpenDoc6(str(src), self.c.swDocPART, self.c.swOpenDocOptions_Silent, "", 0, 0)
        eq = doc.GetEquationMgr()
        for k, v in params.items():
            for i in range(eq.GetCount()):
                if eq.Equation(i).replace(" ", "").startswith(f'"{k}"='):
                    eq.Equation(i, f'"{k}" = {v}')
        doc.ForceRebuild3(False)
        out = self.out_dir / f"{out_name}.SLDPRT"
        doc.SaveAs3(str(out), 0, self.c.swSaveAsOptions_Copy)
        self.sw.CloseDoc(doc.GetTitle())
        return str(out)

    def op_fix_component(self, instance: str):
        self.model.ClearSelection2(True)
        self.features[instance].Select4(False, None, False)
        self.model.FixComponent()
        return {}

    @staticmethod
    def _placement_points(frame):
        # The points define the origin and the positive X/Y directions of the datum.
        span_mm = 25.0
        return [tuple(frame[i][3] * MM for i in range(3)),
                *(tuple((frame[i][3] + span_mm * frame[i][axis]) * MM for i in range(3)) for axis in range(2))]

    def _sketch_points(self, sketch):
        sketch = self._qi(sketch, "Sketch")
        points = sketch.GetSketchPoints2
        if callable(points):
            points = points()
        return {tuple(point.GetID()): point for raw in points or ()
                if (point := self._qi(raw, "SketchPoint")) is not None}

    def _native_3d_sketches(self):
        sketches = {}
        feature = self.model.FirstFeature()
        while feature is not None:
            if feature.GetTypeName2() == "3DProfileFeature":
                sketches[int(feature.GetID())] = feature
            feature = feature.GetNextFeature()
        return sketches

    def op_offset_placement_datum(self, name, frame):
        self.model.ClearSelection2(True)
        sketch_name = name + "_SKETCH"
        if any(self.model.FeatureByName(feature) is not None for feature in (name, sketch_name)):
            raise OpFailed(f"offset placement datum {name} already exists")
        manager = self.model.SketchManager
        if manager.ActiveSketch is not None:
            raise OpFailed("another sketch is active")
        prior_sketches = self._native_3d_sketches()
        old_add_to_db = manager.AddToDB
        manager.Insert3DSketch(True)
        try:
            if manager.ActiveSketch is None:
                raise OpFailed(f"could not start the offset datum sketch {sketch_name}")
            manager.AddToDB = True
            point_ids = []
            for position in self._placement_points(frame):
                point = manager.CreatePoint(*position)
                if point is None:
                    raise OpFailed(f"could not create a defining point for {name}")
                point_ids.append(tuple(point.GetID()))
        finally:
            manager.AddToDB = old_add_to_db
            if manager.ActiveSketch is not None:
                manager.Insert3DSketch(True)
        sketches = self._native_3d_sketches()
        created = sketches.keys() - prior_sketches.keys()
        if len(created) != 1:
            raise OpFailed(f"could not create the 3D sketch for {name}")
        sketch_feature = sketches[created.pop()]
        sketch_feature.Name = sketch_name
        points = self._sketch_points(sketch_feature.GetSpecificFeature2())
        if len(set(point_ids)) != 3 or not set(point_ids) <= points.keys():
            raise OpFailed(f"SolidWorks did not retain the three sketch points for {name}")
        self.model.ClearSelection2(True)
        try:
            for index, point_id in enumerate(point_ids):
                selection = self.model.SelectionManager.CreateSelectData()
                selection.Mark = 1 << index
                if not points[point_id].Select4(index > 0, selection):
                    raise OpFailed(f"could not select a defining point for {name}")
            datum = self.model.FeatureManager.InsertCoordinateSystem(False, False, False)
            if datum is None:
                raise OpFailed(f"could not create offset placement datum {name}")
            datum.Name = name
            self.features[name] = datum
        finally:
            self.model.ClearSelection2(True)
        # Compare the reloaded identity against the objects just created. The
        # verification below already opens and releases the datum selections.
        datum_id = int(datum.GetID())
        driver = (int(sketch_feature.GetID()), tuple(point_ids))
        self.op_update_offset_placement_datum(name, datum_id, frame, driver, verify_only=True)
        self._hide_datum_driver(sketch_feature)
        return {"id": datum_id}

    def _hide_datum_driver(self, sketch):
        """Keep the coordinate system editable without printing its three driver points."""
        hidden = self._k("swVisibilityStateHide", 1)
        if sketch.Visible == hidden:
            return
        self.model.ClearSelection2(True)
        try:
            if not sketch.Select2(False, 0):
                raise OpFailed(f"could not select placement sketch {sketch.Name}")
            self.model.BlankSketch()
            if sketch.Visible != hidden:
                raise OpFailed(f"placement sketch {sketch.Name} remains visible")
        finally:
            self.model.ClearSelection2(True)

    def placement_datum_identity(self, name, *, verify_frame=None):
        datum = self.model.FeatureByName(name)
        sketch_feature = self.model.FeatureByName(name + "_SKETCH")
        if (datum is None or datum.GetTypeName2() != "CoordSys" or sketch_feature is None
                or sketch_feature.GetTypeName2() != "3DProfileFeature"):
            raise OpFailed(f"SolidWorks offset placement datum {name} is missing its original 3D sketch")
        sketch = self._qi(sketch_feature.GetSpecificFeature2(), "Sketch")
        definition = self._qi(datum.GetDefinition(), "CoordinateSystemFeatureData")
        if definition is None or not definition.AccessSelections(self.model, None):
            raise OpFailed(f"could not read the defining points for {name}")
        try:
            x_axis, y_axis = tuple(definition.XAxisEntities or ()), tuple(definition.YAxisEntities or ())
            if (len(x_axis) != 1 or len(y_axis) != 1 or definition.ZAxisEntities
                    or definition.XFlipped or definition.YFlipped or definition.ZFlipped):
                raise OpFailed(f"SolidWorks offset placement datum {name} has changed its axes")
            points = tuple(self._qi(point, "SketchPoint") if point is not None else None
                           for point in (definition.OriginEntity, x_axis[0], y_axis[0]))
            same = self._k("swObjectSame", 1)
            if any(point is None or self.sw.IsSame(point.GetSketch(), sketch) != same for point in points):
                raise OpFailed(f"SolidWorks offset placement datum {name} uses points outside its original sketch")
            ids = tuple(tuple(point.GetID()) for point in points)
            if len(set(ids)) != 3:
                raise OpFailed(f"SolidWorks offset placement datum {name} does not have three distinct defining points")
            if verify_frame is not None:
                self._check_datum_transform(name, definition, verify_frame)
        finally:
            definition.ReleaseSelectionAccess()
        if verify_frame is not None:
            self._check_datum_points(name, sketch_feature, ids, verify_frame)
        return int(datum.GetID()), (int(sketch_feature.GetID()), ids)

    @staticmethod
    def _check_datum_transform(name, definition, frame):
        # Read the transform while the same definition's selections are accessible.
        actual = _coordinate_data(name, definition)
        expected = _assembly_transform_data(frame)
        if (len(actual) < 13 or not math.dist(actual[:9], expected[:9]) <= 1e-5
                or not math.dist(actual[9:12], expected[9:12]) <= 0.001 * MM
                or not math.isclose(actual[12], 1.0, rel_tol=0, abs_tol=1e-6)):
            raise OpFailed(f"SolidWorks datum {name} solved to a different coordinate frame")

    def _check_datum_points(self, name, sketch, point_ids, frame):
        points = self._sketch_points(sketch.GetSpecificFeature2())
        for point_id, target in zip(point_ids, self._placement_points(frame), strict=True):
            point = points.get(point_id)
            if point is None or not math.dist((point.X, point.Y, point.Z), target) <= 0.0001 * MM:
                raise OpFailed(f"SolidWorks offset placement datum {name} did not keep its requested defining points")

    def op_verify_placement_datum(self, name, feature_id, frame, driver_ids):
        if self.placement_datum_identity(name, verify_frame=frame) != (feature_id, driver_ids):
            raise OpFailed(f"SolidWorks offset placement datum {name} or its sketch points changed identity")
        return {"id": feature_id}

    def op_update_offset_placement_datum(self, name, feature_id, frame, driver_ids, *, verify_only=False):
        if self.placement_datum_identity(name) != (feature_id, driver_ids):
            raise OpFailed(f"SolidWorks offset placement datum {name} or its sketch points changed identity")
        sketch = self.model.FeatureByName(name + "_SKETCH")
        _, point_ids = driver_ids
        if verify_only:
            self._check_datum_points(name, sketch, point_ids, frame)
            return {"id": feature_id}

        targets = self._placement_points(frame)
        manager = self.model.SketchManager
        if manager.ActiveSketch is not None:
            raise OpFailed("another sketch is active")
        self.model.ClearSelection2(True)
        try:
            if not sketch.Select2(False, 0):
                raise OpFailed(f"could not select the 3D sketch for {name}")
            self.model.EditSketch()
            active = manager.ActiveSketch
            if active is None or self.sw.IsSame(active, sketch.GetSpecificFeature2()) != self._k("swObjectSame", 1):
                raise OpFailed(f"could not edit the 3D sketch for {name}")
            points = self._sketch_points(active)
            for point_id, target in zip(point_ids, targets, strict=True):
                if point_id not in points or not points[point_id].SetCoords(*target):
                    raise OpFailed(f"could not move a defining point for offset placement datum {name}")
        finally:
            if manager.ActiveSketch is not None:
                manager.Insert3DSketch(True)
            self.model.ClearSelection2(True)
        return {"id": feature_id}

    # ---------- 可编辑的配合：面贴面、孔对孔、基准面距离 ----------
    _PLANE_MATE = MANAGED_MATE

    def _component_planes(self, component):
        """组件的三个默认基准面，按法向轴 X、Y、Z 排。"""
        planes, feature = [], component.FirstFeature()
        while feature is not None and len(planes) < 3:
            if feature.GetTypeName2() == "RefPlane":
                planes.append(feature)
            feature = feature.GetNextFeature()
        if len(planes) < 3:
            raise OpFailed(f"{component.Name2} has no three default reference planes")
        front, top, right = planes
        return right, top, front

    def _plane_mate_owner(self, mate, components):
        """本程序建的配合 → (本件 ID, 目标件 ID)；别的配合返回 None。名字里带着本件的实例名。"""
        found = self._PLANE_MATE.match(str(getattr(self._qi(mate, "Feature"), "Name", "") or ""))
        if found is None or mate.GetMateEntityCount() != 2:
            return None
        ends = [int(ref.GetID()) if (ref := mate.MateEntity(i).ReferenceComponent) is not None else None for i in range(2)]
        owners = [i for i in ends if i in components and components[i].Name2 == found.group(1)]
        if len(owners) != 1 or None in ends or ends[0] == ends[1]:
            return None
        return owners[0], next(i for i in ends if i != owners[0])

    def _drop_plane_mates(self, mates):
        for mate in mates:
            self.model.ClearSelection2(True)
            if not self._qi(mate, "Feature").Select2(False, 0) or not self.model.Extension.DeleteSelection2(0):
                raise OpFailed("could not remove a plane mate")

    _MATE_LABELS = {"plane": "定位", "face": "贴合", "concentric": "同轴", "parallel": "平行"}

    def _contact_plan(self, component, target, rows):
        """两件真实面之间的面贴面、孔对孔方案；没有接触时返回 None。"""
        from .contact_faces import read_component_faces

        faces = read_component_faces(self, target), read_component_faces(self, component)
        plan = contact_mates(*faces, rows)
        for row in plan or ():
            if "target_face" in row:
                row["target_face"], row["own_face"] = faces[0][row["target_face"]], faces[1][row["own_face"]]
        return plan

    def _mate_options(self, row):
        """→ (配合类型, 距离 m, [(对齐, 翻转)])。组件已在正确位置，选错方向会被挪动，再试下一个。"""
        same, opposite = self.c.swMateAlignALIGNED, self.c.swMateAlignANTI_ALIGNED
        if row["type"] == "face":
            return self.c.swMateCOINCIDENT, 0, [(opposite, False), (same, False)]
        align, other = (same, opposite) if row["aligned"] else (opposite, same)
        if row["type"] == "concentric":
            return self.c.swMateCONCENTRIC, 0, [(align, False), (other, False)]
        if row["type"] == "parallel":
            return self.c.swMatePARALLEL, 0, [(align, False)]
        distance = abs(row["distance_mm"]) * MM
        if distance <= 1e-9:
            return self.c.swMateCOINCIDENT, 0, [(align, False)]
        first = row["distance_mm"] < 0
        return self.c.swMateDISTANCE, distance, [(align, first), (align, not first)]

    def _add_mates(self, component, target, plan, transform):
        """逐个加配合，每加一个就核对组件没有被挪动；有一个加不上就全部撤掉、恢复原位。"""
        from .contact_faces import pick_face

        def pick_plane(plane):
            return lambda append: plane.Select2(append, 1)

        expected = _assembly_transform_data(transform)
        own, other = self._component_planes(component), self._component_planes(target)
        made = []
        try:
            for row in plan:
                kind, distance, options = self._mate_options(row)
                if "target_face" in row:
                    ends = pick_face(self, target, row["target_face"]), pick_face(self, component, row["own_face"])
                else:
                    ends = pick_plane(other[row["axis"]]), pick_plane(own[row["own"]])
                failure = f"{component.Name2} moved when its {row['type']} mate was added"
                for align, flip in options:
                    self.model.ClearSelection2(True)
                    if not ends[0](False) or not ends[1](True):
                        raise OpFailed(f"cannot select the {row['type']} mate references of {component.Name2}")
                    mate = self.model.AddMate5(kind, align, flip, distance, distance, distance, 0, 0,
                                               0, 0, 0, False, False, 0, 0)
                    status = None
                    if isinstance(mate, tuple):
                        mate, status = mate
                    if mate is not None:
                        made.append(mate)
                    if mate is None or status not in (None, self._k("swAddMateError_NoError", 1)):
                        failure = f"AddMate5 {row['type']} mate returned {status}"
                    elif self._matches_assembly_transform(component, expected):
                        break
                    if mate is not None:
                        self._drop_plane_mates([made.pop()])
                    component.Transform2 = self.math.CreateTransform(expected)
                else:
                    raise OpFailed(failure)
                self._qi(made[-1], "Feature").Name = f"{component.Name2}_{self._MATE_LABELS[row['type']]}{'XYZ'[row['axis']]}"
        except Exception:
            self._drop_plane_mates(made)
            component.Transform2 = self.math.CreateTransform(expected)
            raise
        finally:
            self.model.ClearSelection2(True)
        return made

    def _mate_to(self, component, candidates, transform):
        """candidates：[(目标组件, 基准面配合)]。依次找能面贴面、孔对孔的目标件；都不行就对第一个用基准面距离配合。
        返回 (配合, 用的是第几个候选, 配合方案, 接触配合没建成的原因)。"""
        reasons = []
        for index, (target, rows) in enumerate(candidates):
            try:  # 读不到面、加不上都不影响装配，仍有距离配合
                if (plan := self._contact_plan(component, target, rows)) is None:
                    continue
                return self._add_mates(component, target, plan, transform), index, plan, reasons
            except Exception as e:  # noqa: BLE001
                reasons.append(f"{target.Name2}: {e}")
        target, rows = candidates[0]
        plan = [{"type": "plane", **row} for row in rows]
        return self._add_mates(component, target, plan, transform), 0, plan, reasons

    def _fix_unmated(self, instance: str, transform, reason: str):
        comp = self.features[instance]
        if transform is not None:
            comp.Transform2 = self.math.CreateTransform(_assembly_transform_data(transform))
        self.model.ClearSelection2(True)
        comp.Select4(False, None, False)
        self.model.FixComponent()
        self.readback.setdefault("unmated_components", []).append({"instance": instance, "reason": reason})
        return {"mate": "fixed_at_transform", "reason": reason}

    def op_mate_planes(self, instance: str, target: str, rows, transform, coordinate: dict, others=()):
        candidates = [(target, rows), *((o["target"], o["rows"]) for o in others)]
        try:
            made, index, plan, reasons = self._mate_to(
                self.features[instance], [(self.features[name], r) for name, r in candidates], transform)
        except Exception as e:  # noqa: BLE001
            result = self.op_mate_coordinate(**coordinate)
            return {**result, "plane_mate_error": str(e)}
        self.__dict__.setdefault("_plane_mates", {})[instance] = made
        types = [row["type"] for row in plan]
        self.readback.setdefault("component_mates", {})[instance] = {"to": candidates[index][0], "types": types}
        return {"mate": "contact" if {"face", "concentric"} & set(types) else "planes", "target": candidates[index][0],
                "types": types, **({"contact_mate_errors": reasons} if reasons else {})}

    def op_verify_plane_mates(self, transforms):
        """整体重建后复核位置。被配合带偏的件恢复原位并固定，报给使用者，不能把错位的装配交出去。"""
        failed = []
        made = self.__dict__.get("_plane_mates", {})
        for instance, transform in transforms.items():
            if instance in made and not self._matches_assembly_transform(
                    self.features[instance], _assembly_transform_data(transform)):
                self._drop_plane_mates(made.pop(instance))
                self.readback.get("component_mates", {}).pop(instance, None)
                self._fix_unmated(instance, transform, "整体重建后位置偏离设计")
                failed.append(instance)
        if failed:
            self.model.ForceRebuild3(False)
            if moved := [i for i, t in transforms.items() if i in made and not self._matches_assembly_transform(
                    self.features[i], _assembly_transform_data(t))]:
                raise OpFailed(f"assembly components moved from their planned positions: {moved}")
        return {"mated": len(made), "fixed": failed}

    def _placement_mate_peers(self, component, components, datum=None):
        owner = int(component.GetID())
        peers = []
        datum_links = 0
        for item in component.GetMates() or ():
            mate = self._qi(item, "Mate2") if item is not None else None
            if mate is not None and self._plane_mate_owner(mate, components):
                continue
            if mate is None or mate.Type != self.c.swMateCOORDINATE or mate.GetMateEntityCount() != 2:
                raise OpFailed(f"component {owner} has a mate outside its planned coordinate links")
            endpoints = []
            for index in range(2):
                entity = mate.MateEntity(index)
                ref = entity.ReferenceComponent
                native_id = int(ref.GetID()) if ref is not None else None
                if native_id in components and components[native_id].Name2 == ref.Name2:
                    endpoints.append(native_id)
                elif (datum is not None and entity.ReferenceType2 == self._k("swSelCOORDSYS", 61)
                      and self.sw.IsSame(entity.Reference, datum) == self._k("swObjectSame", 1)):
                    endpoints.append(None)
                else:
                    raise OpFailed(f"component {owner} has a mate outside its planned coordinate links")
            if owner not in endpoints or endpoints[0] == endpoints[1]:
                raise OpFailed(f"component {owner} has an invalid coordinate mate")
            peer = endpoints[1] if endpoints[0] == owner else endpoints[0]
            if peer is None:
                datum_links += 1
            else:
                peers.append(peer)
        if datum is not None and datum_links != 1:
            raise OpFailed(f"component {owner} is not mated to its registered offset placement datum")
        return sorted(peers)

    def op_move_fixed_occurrences(self, moves, *, followers=None, datum_targets=None, verify_only=False, check_only=False):
        assembly = self._qi(self.model, "AssemblyDoc")
        components = {int(comp.GetID()): comp for comp in assembly.GetComponents(True) or ()}
        approved = followers or {}
        datums = {}
        for native_id, (name, feature_id) in (datum_targets or {}).items():
            feature = self.model.FeatureByName(name)
            if feature is None or int(feature.GetID()) != feature_id:
                raise OpFailed(f"component {native_id} lost its offset placement datum {name}")
            datums[native_id] = feature
        remate = self._affected_plane_mates(components, moves)
        following, peers = {}, {native_id: [] for native_id in moves if native_id not in remate}
        for native_id in moves:
            component = components.get(native_id)
            if component is None:
                raise OpFailed(f"component {native_id} is missing from the active assembly configuration")
            if native_id in remate:
                if component.IsFixed():
                    raise OpFailed(f"component {native_id} is fixed but still has editable plane mates")
                continue
            if native_id in datums:
                if component.IsFixed():
                    raise OpFailed(f"component {native_id} must remain mated to its offset placement datum")
            elif not component.IsFixed():
                if native_id not in approved:
                    raise OpFailed(f"component {native_id} must be fixed or follow a verified coordinate mate")
                target_id = approved[native_id]
                following[native_id] = target_id
                peers[native_id].append(target_id)
                if target_id in peers:
                    peers[target_id].append(native_id)
        if not check_only and following != approved:
            raise OpFailed("component fixed status changed after placement preflight")
        for native_id, expected in peers.items():
            if self._placement_mate_peers(components[native_id], components, datums.get(native_id)) != sorted(expected):
                raise OpFailed(f"component {native_id} has a mate outside its planned coordinate links")
        poses = {}
        for native_id, (parent, _) in remate.items():
            for i in (native_id, parent):
                poses[i] = moves[i] if i in moves else _matrix_from_transform(components[i].Transform2.ArrayData)
        plans = {i: plane_mate_rows(poses[parent], poses[i]) for i, (parent, _) in remate.items()}
        if None in plans.values():
            raise OpFailed("a tilted placement cannot keep its editable plane mates")
        if check_only:
            return following
        if not verify_only:
            for _, mates in remate.values():
                self._drop_plane_mates(mates)

        for native_id, transform in moves.items():
            component = components[native_id]
            target = _assembly_transform_data(transform)
            if native_id in remate:
                if verify_only and not self._matches_assembly_transform(component, target):
                    raise OpFailed(f"component {native_id} did not keep its requested placement")
                if not verify_only:
                    component.Transform2 = self.math.CreateTransform(target)
                continue
            if native_id in following or native_id in datums:
                if verify_only and not self._matches_assembly_transform(component, target):
                    raise OpFailed(f"component {native_id} did not follow its coordinate mate")
                continue
            if not verify_only:
                self.model.ClearSelection2(True)
                try:
                    if not component.Select4(False, None, False):
                        raise OpFailed(f"cannot select component {native_id}")
                    assembly.UnfixComponent()
                    if component.IsFixed():
                        raise OpFailed(f"cannot float component {native_id}")
                    component.Transform2 = self.math.CreateTransform(target)
                    self.model.ClearSelection2(True)
                    if not component.Select4(False, None, False):
                        raise OpFailed(f"cannot reselect component {native_id}")
                    assembly.FixComponent()
                finally:
                    self.model.ClearSelection2(True)
            if not component.IsFixed() or not self._matches_assembly_transform(component, target):
                raise OpFailed(f"component {native_id} did not keep its requested fixed placement")
        if not verify_only:
            for native_id, (parent, _) in remate.items():
                self._mate_to(components[native_id], [(components[parent], plans[native_id])], poses[native_id])
        return {}

    def _affected_plane_mates(self, components, moves):
        """自己或所挂的件要移动的组件 → (所挂件 ID, 三个配合)，所挂的件排在前面。"""
        found = {}
        for native_id, component in components.items():
            for item in component.GetMates() or ():
                mate = self._qi(item, "Mate2") if item is not None else None
                link = self._plane_mate_owner(mate, components) if mate is not None else None
                if link and link[0] == native_id:
                    found.setdefault(native_id, (link[1], []))[1].append(mate)
                    if found[native_id][0] != link[1]:
                        raise OpFailed(f"component {native_id} has plane mates to more than one component")
        out = {}

        def visit(native_id, seen=()):
            if native_id in out or native_id not in found or native_id in seen:
                return
            parent, mates = found[native_id]
            visit(parent, (*seen, native_id))
            if native_id in moves or parent in moves:
                if len(mates) != 3:
                    raise OpFailed(f"component {native_id} has {len(mates)} of its 3 plane mates")
                out[native_id] = parent, mates

        for native_id in found:
            visit(native_id)
        return out

    def op_verify_offset_transforms(self, transforms):
        """Check all editable offsets after the final full solve, including early occurrences."""
        for instance, transform in transforms.items():
            comp = self.features[instance]
            if comp.IsFixed() or not self._matches_assembly_transform(comp, _assembly_transform_data(transform)):
                raise OpFailed(f"final offset coordinate placement differs for {instance}")
        return {"verified": len(transforms)}

    def op_mate_coordinate(self, instance: str, ref: str, target_instance: str | None, target_ref: str,
                           frame: dict | None, fallback: str | None, expected_transform=None):
        """坐标系重合配合（swMateCOORDINATE，一次约束 6 个自由度）。
        frame 非空（有 offset/rotate 或阵列副本）：先在装配中按世界位姿建参考坐标系 frame["name"]，再与组件坐标系重合。
        不用"坐标系重合 + 距离/角度配合"：坐标系配合已满约束，再加距离/角度会过定义；拆成 3 距离 + 3 角度又有翻转歧义。
        失败时退回按已放入的位姿固定组件（fixed_at_transform），oplog 记原因。"""
        comp = self.features[instance]
        asm_title = self.model.GetTitle().rsplit(".", 1)[0]
        try:
            target_feat = None
            if frame:
                o = [v * MM for v in frame["origin"]]
                r = [math.radians(v) for v in frame["rotate_deg"]]
                self.model.ClearSelection2(True)
                # TODO(实机核对): 装配环境下 CreateCoordinateSystemUsingNumericalValues 是否可用（SW 2021+），
                #   以及 X/Y/Z 旋转的顺序是否为固定轴 X→Y→Z（与 IR rotate_xyz 一致：R = Rz·Ry·Rx）
                target_feat = self.model.FeatureManager.CreateCoordinateSystemUsingNumericalValues(
                    True, o[0], o[1], o[2], True, r[0], r[1], r[2])
                if target_feat is None:
                    raise OpFailed("CreateCoordinateSystemUsingNumericalValues (assembly) failed")
                target_feat.Name = frame["name"]
                self.features[frame["name"]] = target_feat
            elif target_instance is None:
                target_feat = self.features.get(target_ref)
                if target_feat is None:
                    raise OpFailed(f"assembly coordinate system {target_ref} was not found")
            self.model.ClearSelection2(True)
            a = f"{ref}@{comp.Name2}@{asm_title}"
            if not self.model.Extension.SelectByID2(a, "COORDSYS", 0, 0, 0, False, 1, None, 0):
                raise OpFailed(f"cannot select {a}")
            if target_feat is not None:
                if not target_feat.Select2(True, 1):
                    raise OpFailed(f"cannot select assembly csys {target_feat.Name}")
            elif target_instance:
                tc = self.features[target_instance]
                b = f"{target_ref}@{tc.Name2}@{asm_title}"
                if not self.model.Extension.SelectByID2(b, "COORDSYS", 0, 0, 0, True, 1, None, 0):
                    raise OpFailed(f"cannot select {b}")
            mate = self.model.AddMate5(self.c.swMateCOORDINATE, self.c.swMateAlignALIGNED, False, 0, 0, 0, 0, 0,
                                       0, 0, 0, False, False, 0, 0)
            if isinstance(mate, tuple):
                mate, status = mate
                if status != self._k("swAddMateError_NoError", 1):
                    raise OpFailed(f"AddMate5 coordinate mate returned {status}")
            if mate is None:
                raise OpFailed("AddMate5 coordinate mate failed")
            if expected_transform is not None:
                # Solve dirty features here. The compiled assembly still forces a
                # full rebuild and checks all offsets together before saving.
                expected = _assembly_transform_data(expected_transform)
                rebuild = getattr(self.model, "EditRebuild3", None)
                if not (rebuild and rebuild() and self._matches_assembly_transform(comp, expected)):
                    if not self.model.ForceRebuild3(False):
                        raise OpFailed(f"could not solve offset coordinate mate for {instance}")
                    if not self._matches_assembly_transform(comp, expected):
                        raise OpFailed(f"solved offset coordinate mate differs from the requested placement of {instance}")
                if comp.IsFixed() or self._placement_mate_peers(comp, {int(comp.GetID()): comp}, target_feat):
                    raise OpFailed(f"{instance} did not retain its offset coordinate mate")
            via = frame["name"] if frame else target_ref if target_feat is not None else None
            return {"mate": "coordinate", "via": via}
        except Exception as e:  # noqa: BLE001
            if fallback is None:
                raise
            return self._fix_unmated(instance, None, str(e))

    # ---------- 工程图 ----------
    def op_new_drawing(self, sheet: str, template: str, width: float, height: float, scale: float, projection: str,
                       review_weight: bool = False, bind_revision: bool = False, model_material: bool = False):
        key = sheet_template_key(sheet, (width, height))
        tpl = template or drawing_template(self.sw, self.c, self.templates, sheet, key)
        if isinstance(tpl, str) and tpl:
            tpl = str(Path(tpl))
        self.model = self.sw.NewDocument(tpl, self.c.swDwgPapersUserDefined, width * MM, height * MM)
        if self.model is None:
            raise OpFailed(f"NewDocument(drawing) failed for {tpl!r}")
        self.op_set_units("MMGS")
        sh = self.model.GetCurrentSheet()
        properties = sh.GetProperties2()
        if sheet_projection(properties) != projection:
            paper, format_, scale1, scale2, _, paper_w, paper_h, same_properties = properties
            sh.SetProperties2(int(paper), int(format_), scale1, scale2, projection == "first_angle", paper_w, paper_h,
                              bool(same_properties))
        num, den = (scale, 1) if scale >= 1 else (1, 1 / scale)
        if sheet_format := stock_sheet_format(self.sw, self.c, self.templates, key, tpl):
            from .sheet_format import apply

            self.gb_sheet_format = apply(self, sheet_format, sh, width, height, projection, num, den)
            self.has_sheet_format = True
        sh.SetScale(num, den, False, False)
        actual_properties = sh.GetProperties2()
        if sheet_projection(actual_properties) != projection:
            raise OpFailed(f"SolidWorks drawing sheet did not switch to {projection}")
        if not actual_properties[3] or not math.isclose(actual_properties[2] / actual_properties[3], scale, abs_tol=1e-7):
            raise OpFailed(f"SolidWorks drawing sheet did not apply scale {scale:g}")
        if any(not math.isclose(actual, planned * MM, rel_tol=0, abs_tol=1e-6)
               for actual, planned in zip(actual_properties[5:7], (width, height))):
            actual_width, actual_height = (value / MM for value in actual_properties[5:7])
            raise OpFailed(f"SolidWorks template paper is {actual_width:g} x {actual_height:g} mm, "
                           f"but the drawing plan requires {width:g} x {height:g} mm; "
                           f"configure templates.sheet_format_{key} with a matching frame")
        self._stock_quantity_frame = (not sheet_format and isinstance(tpl, (str, Path))
                                      and Path(tpl).stem.lower() in {"gb_a2", "gb_a3"})
        self.require_revision_link = bind_revision and self.gb_sheet_format
        if not sheet_format:
            from .sheet_format import bind_embedded_identity, embedded_gb

            self.require_revision_link = bind_revision and embedded_gb(tpl)
            self.has_sheet_format = bind_embedded_identity(self, tpl, review_weight=review_weight,
                                                           bind_revision=bind_revision, model_material=model_material)
            if self.require_revision_link and not self.has_sheet_format:
                raise OpFailed("SolidWorks embedded GB frame is missing its title links")
        self.views: dict[str, Any] = {}
        self._new_sheet_id = id(self.model)
        self.readback.pop("hole_tag_retry", None)
        return {"template": tpl, "projection": projection}

    def op_model_view(self, view: str, sw_view: str, model: str, center, scale: float, rotate_deg: float, display: str,
                      measure_print_outline: bool = False, from_saved_part: bool = False, verify_role: bool = False):
        if from_saved_part:
            if (not self.saved_path or self.saved_path.name != model or not model.endswith(".SLDPRT")
                    or not self.saved_path.is_file() or self.saved_path.resolve().parent != self.out_dir.resolve()):
                raise OpFailed("turned view requires the just-saved part in the same output directory")
            model = str(self.saved_path.resolve())
        sheet = self.model.GetCurrentSheet() if not self.views else None
        sheet_scale = sheet.GetProperties2()[2:4] if sheet is not None else None
        position = (center[0] * MM, center[1] * MM, 0)
        v = self.model.CreateDrawViewFromModelView3(model, sw_view, *position)
        if v is None:
            source = self.sw.GetOpenDocumentByName(model)
            if source is None:
                source = self.sw.OpenDoc6(model, self._doctype(model), self.c.swOpenDocOptions_Silent | self.c.swOpenDocOptions_ReadOnly,
                                          "", 0, 0)
                if isinstance(source, tuple):
                    source, *_ = source
                if source is not None:
                    self.sw.ActivateDoc3(self.model.GetTitle(), False, self.c.swDontRebuildActiveDoc, 0)
                    v = self.model.CreateDrawViewFromModelView3(model, sw_view, *position)
            if v is None:
                names = (source.GetModelViewNames() or ()) if source is not None else ()
                localized = SW_ZH_CN_VIEWS.get(sw_view)
                if localized in names:
                    v = self.model.CreateDrawViewFromModelView3(model, localized, *position)
                if v is None:
                    raise OpFailed(f"CreateDrawViewFromModelView3({sw_view}) failed; available model views: {names}")
        # SolidWorks can set the sheet's scale automatically when the first view is inserted.
        if sheet is not None and sheet.GetProperties2()[2:4] != sheet_scale:
            sheet.SetScale(*sheet_scale, False, False)
        v.UseSheetScale = False
        v.ScaleDecimal = scale
        if not math.isclose(v.ScaleDecimal, scale, rel_tol=0, abs_tol=1e-6):
            raise OpFailed(f"{view}: SolidWorks did not apply view scale {scale:g}")
        if rotate_deg:
            v.Angle = math.radians(rotate_deg)
        if verify_role and standard_view_role(v) != view:
            raise OpFailed(f"{view}: SolidWorks did not apply the planned orientation and rotation")
        if verify_role and Path(model).is_absolute():
            self._tube_source = Path(model).resolve()
        v.SetDisplayMode4(False, self.c.swHIDDEN_GREYED if display == "hidden_visible" else self.c.swHIDDEN, False, True, False)
        self.views[view] = v
        if measure_print_outline:
            self.readback.setdefault("print_view_names", {})[view] = (str(v.Name), scale)
        return {"name": v.Name}

    def op_break_view(self, view: str, breaks, scale: float, gap: float, center):
        """Project the shaft's model breaks into the unbroken view before applying them."""
        from .part_drawing_geometry import project_model_points_mm

        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"break_view: no view {view!r}")
        v = self._qi(v, "View")
        orient = self._k("swBreakLineVertical", 2)
        style = self._k("swBreakLine_Curve", 3)
        viewport_x = v.Position[0] / MM
        for a, b in breaks:
            ends = project_model_points_mm(self, v, [(0., 0., a), (0., 0., b)])
            start, end = sorted((x - viewport_x) * MM for x, _ in ends)
            if end - start <= gap * MM or not v.InsertBreak3(orient, start, end, style, 1, False):
                raise OpFailed(f"{view}: could not insert native break at {a:g}–{b:g} mm")
        self.model.ClearSelection2(True)
        try:
            if not self.model.ActivateView(v.Name) or not self.model.Extension.SelectByID2(
                v.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0
            ):
                raise OpFailed(f"{view}: could not select the drawing view for its break")
            self._qi(self.model, "DrawingDoc").BreakView()
        finally:
            self.model.ClearSelection2(True)
        if not v.IsBroken() or len(v.GetBreakLines() or ()) != len(breaks):
            raise OpFailed(f"{view}: the expected native breaks were not applied")
        v.BreakLineGap = gap * MM
        if not math.isclose(v.BreakLineGap / MM, gap, abs_tol=.001):
            raise OpFailed(f"{view}: could not set the native break gap")
        self.model.EditRebuild3()
        x0, y0, x1, y1 = v.GetOutline()
        old_center = ((x0 + x1) / 2, (y0 + y1) / 2)
        position = tuple(p + target * MM - actual for p, target, actual in zip(v.Position, center, old_center, strict=True))
        v.Position = self.win32.VARIANT(self.pythoncom.VT_ARRAY | self.pythoncom.VT_R8, position)
        self.model.EditRebuild3()
        x0, y0, x1, y1 = (value / MM for value in v.GetOutline())
        if math.dist(((x0 + x1) / 2, (y0 + y1) / 2), center) > .5:
            raise OpFailed(f"{view}: broken view could not be moved to the planned center")
        return {"breaks": len(breaks), "gap_mm": gap, "outline_mm": [x0, y0, x1, y1]}

    def op_flat_pattern_view(self, model: str, center, scale: float):
        from .sheet_metal import FLAT_CONFIGURATION_SUFFIX

        source = self._qi(self.sw.GetOpenDocumentByName(model), "ModelDoc2")
        folded = ""
        if source is not None:
            configurations = source.GetConfigurationNames()
            if isinstance(configurations, (list, tuple)):
                active = self._qi(source.ConfigurationManager, "ConfigurationManager").ActiveConfiguration.Name
                if active + FLAT_CONFIGURATION_SUFFIX in configurations:
                    folded = active
        v = self.model.CreateFlatPatternViewFromModelView3(model, folded, center[0] * MM, center[1] * MM, 0, False, False)
        if v is None or not v.IsFlatPatternView():
            raise OpFailed("flat pattern view failed")
        if folded and v.ReferencedConfiguration != folded + FLAT_CONFIGURATION_SUFFIX:
            raise OpFailed("flat-pattern view did not reference the saved flat configuration")
        if folded and v.GetBendLineCount():
            v.ShowSheetMetalBendNotes = True
            self.readback["native_flat_bend_view"] = v.Name
        v.UseSheetScale = False
        v.ScaleDecimal = scale
        if not math.isclose(v.ScaleDecimal, scale, rel_tol=0, abs_tol=1e-6):
            raise OpFailed("SolidWorks did not apply the planned flat-pattern view scale")
        self.views["flat_pattern"] = v
        return {"name": v.Name, "scale": v.ScaleDecimal}

    def op_sheet_centerlines(self, lines, owners=None):
        """Keep each assembly axis in the same projected sketch as its revolved component."""
        if owners is not None:
            try:
                for role, segment in zip(owners, lines, strict=True):
                    view = self.views[role]
                    self.model.ClearSelection2(True)
                    if self.model.ActivateView(view.Name) is False:
                        raise OpFailed(f"could not activate {role} for centerline")
                    a, b = self._view_sketch_points(view, segment)
                    if self.model.SketchManager.CreateCenterLine(*a[:3], *b[:3]) is None:
                        raise OpFailed(f"could not draw {role} centerline")
            finally:
                self.model.ClearSelection2(True)
                self.model.ActivateView("")
            return {"lines": len(lines), "owners": owners}
        try:
            self.model.EditSheet()
        except Exception:  # noqa: BLE001
            pass
        sm = self.model.SketchManager
        n = 0
        for (x1, y1), (x2, y2) in lines:
            if sm.CreateCenterLine(x1 / 1000, y1 / 1000, 0, x2 / 1000, y2 / 1000, 0) is not None:
                n += 1
        self.model.ClearSelection2(True)
        return {"lines": n}

    def op_shaft_centerline(self, view: str, points):
        native = self.views[view]
        self.model.ActivateView(native.Name)
        self.model.ClearSelection2(True)
        try:
            for index, (x, y) in enumerate(points):
                if not self._select_drawing_entity(native.Name, "shaft axis", (x, y), ("EDGE", "SILHOUETTE"), index + 1):
                    raise OpFailed("SolidWorks could not select the two projected bore walls for its centerline")
            if self._qi(self.model, "DrawingDoc").InsertCenterLine2() is None:
                raise OpFailed("SolidWorks could not insert the native shaft centerline")
        finally:
            self.model.ClearSelection2(True)
        return {"view": view}

    def op_record_shaft_drawing(self, refs):
        from .shaft_drawing import RECIPE, read

        dimensions = self.readback.get("shaft_dimensions", {})
        if set(dimensions) != set(refs):
            raise OpFailed("SolidWorks omitted planned native shaft dimensions")
        recipe = {"view": self.views["front"].Name, "dimensions": dimensions}
        self.op_set_custom_properties({RECIPE: json.dumps(recipe)})
        evidence = read(self)
        if evidence is None:
            raise OpFailed("SolidWorks did not persist the shaft drawing recipe")
        return {"dimensions": len(evidence["dimensions"]), "section": evidence.get("section")}

    def op_record_broken_tube_print_plan(self, plan):
        return self.op_set_custom_properties({BROKEN_TUBE_PRINT_PLAN: json.dumps(plan, separators=(",", ":"))})

    def _saved_broken_tube_print_plan(self):
        properties = self.model.Extension.CustomPropertyManager("")
        if BROKEN_TUBE_PRINT_PLAN not in (properties.GetNames() or ()):
            return None
        saved = properties.Get6(BROKEN_TUBE_PRINT_PLAN, False)
        try:
            plan = json.loads(saved[2] if isinstance(saved, tuple) else saved)
            if not any(view.get("type") == "front" and view.get("broken_tube") for view in plan["views"]):
                raise ValueError("missing front view geometry")
            if len(plan["sheet_size_mm"]) != 2 or plan.get("expects_bom") is not False:
                raise ValueError("invalid print sheet")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise OpFailed("SolidWorks drawing has invalid saved broken tube print metadata") from exc
        return plan

    def op_verify_shaft_drawing(self, refresh: bool = False, expected_sources=()):
        from .shaft_drawing import read

        return read(self, refresh=refresh, expected_sources=expected_sources)

    def op_center_marks(self, view: str, types: int = 5, connection: int = 0):
        """孔/槽中心符号（GB：孔画十字中心线）：IView.AutoInsertCenterMarks2，尺寸、间隙、延长线用文档设置。
        types 为 swAutoInsertCenterMarkTypes_e 位掩码（孔 1 | 槽 4；不含圆角 2，免得外形圆角也加中心符号）。
        TODO 实机核对：枚举取值与 2022/2024/2026 的参数语义。"""
        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"view {view} not on sheet")
        self.model.ActivateView(v.Name)
        ok = v.AutoInsertCenterMarks2(types, connection, True, True, True, 0.0, 0.0, False, False, 0.0)
        if not ok:
            raise OpFailed(f"{view}: AutoInsertCenterMarks2 返回 False")
        return {"view": view}

    def op_verify_turned_views(self, model, centers, scale):
        self.op_rebuild_drawing_views()
        outlines = {}
        for key, (cx, cy) in centers.items():
            view = self.views[key]
            document = view.ReferencedDocument
            if document is None and key != "top":
                document = view.GetBaseView().ReferencedDocument
            if (document is None or self.saved_path.name != model
                    or Path(document.GetPathName()).resolve() != self.saved_path.resolve()):
                raise OpFailed(f"unexpected drawing reference for {model}")
            x, y, u, v = (value/MM for value in view.GetOutline())
            if not (math.isclose(view.ScaleDecimal, scale, abs_tol=1e-6)
                    and 15 <= x < u <= 405 and 55 <= y < v <= 283
                    and abs((x+u)/2-cx) <= .25 and abs((y+v)/2-cy) <= .25):
                raise OpFailed(f"unexpected turned view scale or outline: {key}")
            if any(x < c and u > a and y < d and v > b for a, b, c, d in outlines.values()):
                raise OpFailed(f"overlapping turned views: {key}")
            outlines[key] = [x, y, u, v]
        return outlines

    def op_verify_bend_review(self, model, centers, scale, targets, expected_notes):
        from .bend_review import verify_bend_review

        return verify_bend_review(self, model, centers, scale, targets, expected_notes)

    def op_verify_turned_dimensions(self, targets, expected_notes=()):
        if expected_notes:
            from ...pdf_delivery import match_native_notes

            try:
                match_native_notes(expected_notes, self.drawing_technical_notes())
            except ValueError as exc:
                raise OpFailed(str(exc)) from exc
        pending = self._native_view_dimensions(self.views["front"])
        for target in targets:
            matches = [row for row in pending if row["associative"] and row["nominal"]
                       and row["kind"] == ("diameter" if target.get("prefix") else "linear")
                       and bool(row.get("projected_diameter")) == bool(target.get("prefix"))
                       and math.isclose(row["value_mm"], target["value"], abs_tol=.001)
                       and row.get("plus_minus_mm") == target.get("plus_minus_mm")]
            if len(matches) != 1:
                raise OpFailed(f"missing or ambiguous turned dimension {target['ref']}")
            pending.remove(matches[0])
        return {"verified": len(targets)}

    def op_rebuild_drawing_views(self):
        if not self.model.EditRebuild3():
            raise OpFailed("EditRebuild3 未能更新图纸视图")
        return {}

    def _select_drawing_entity(self, view_name, ref, point, kinds, index, *, arc=False):
        if point is None:
            raise OpFailed(f"{ref}: 缺少计划的图纸选取点")
        x, y = point
        ext = self.model.Extension
        selected_kind = next((kind for kind in kinds
                              if ext.SelectByID2("", kind, x * MM, y * MM, 0, index > 1, 0, None, 0)), None)
        manager = self.model.SelectionManager
        count = manager.GetSelectedObjectCount2(-1)
        expected_count = index if selected_kind else index - 1
        # SW can insert the view itself anywhere in the selection list, even on a miss.
        if count > expected_count:
            drawing_view = self._k("swSelDRAWINGVIEWS", 12)
            for i in range(count, 0, -1):
                if manager.GetSelectedObjectType3(i, -1) == drawing_view:
                    manager.DeSelect2(i, -1)
            count = manager.GetSelectedObjectCount2(-1)
        if selected_kind is None:
            return False
        if selected_kind == "SILHOUETTE" and count == index and manager.GetSelectedObjectType3(index, -1) != self._k("swSelSILHOUETTES", 46):
            manager.DeSelect2(index, -1)
            return False
        owner = self._qi(manager.GetSelectedObjectsDrawingView2(index, -1), "View") if count == index else None
        if owner is None or owner.Name != view_name:
            raise OpFailed(f"{ref}: 选取点 ({x:g}, {y:g}) mm 未在要求的视图中选中新的实体")
        if arc:
            edge = self._qi(manager.GetSelectedObject6(index, -1), "Edge")
            curve = self._qi(edge.GetCurve(), "Curve") if edge is not None else None
            if curve is None or not curve.IsCircle():
                raise OpFailed(f"{ref}: 选取点 ({x:g}, {y:g}) mm 未命中圆弧")
        return True

    def op_ordinate_dimensions(self, view: str, orient: str, datum, datum_corner, position, datum_ref: str, targets,
                               extent_datum: bool = False, required: bool = False, profile_vertices_mm=None):
        from .part_drawing_geometry import pick_extent, pick_wall_vertex, select_slot_center, visible_vertices

        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name):
            raise OpFailed(f"{view}: 无法激活坐标尺寸所属视图")
        if orient not in ("h", "v") or datum is None or position is None:
            raise OpFailed(f"{datum_ref}: 缺少计划的基准或尺寸位置")
        old = {d["name"] for d in self._native_view_dimensions(v)}
        ext = self.model.Extension
        dim_type = self._k("swHorizontalOrdinate", 3) if orient == "h" else self._k("swVerticalOrdinate", 2)
        self.model.ClearSelection2(True)
        try:
            selected = False
            if profile_vertices_mm is not None:
                from .notch_drawing import select

                if len(profile_vertices_mm) != 1 + len(targets):
                    raise OpFailed(f"{datum_ref}: incomplete profile vertex selection")
                select(self, v, profile_vertices_mm)
                selected = True
            elif not extent_datum:
                selected = datum_corner is not None and self._select_drawing_entity(v.Name, datum_ref, datum_corner, ("VERTEX",), 1)
                selected = selected or self._select_drawing_entity(v.Name, datum_ref, datum, ("EDGE",), 1)
            if not selected:
                axis = 0 if orient == "h" else 1
                data = self.model.SelectionManager.CreateSelectData()
                data.View = v
                vertices = list(visible_vertices(self, v))
                if vertices:
                    point, entity = pick_extent(vertices, axis, False, datum[1-axis] * MM)
                    if math.isclose(point[axis], datum[axis] * MM, rel_tol=0, abs_tol=0.02 * MM):
                        selected = entity.Select4(False, data)
            if not selected:
                raise OpFailed(f"{datum_ref}: 无法选择基准轮廓")
            wall_vertices = None
            for index, target in enumerate(targets if profile_vertices_mm is None else (), start=2):
                kinds = ("EDGE",) if target["arc"] else ("VERTEX", "EDGE")
                # On a V-bottom slot SW 2024 can select the floor behind
                # the mark. Pick the native slot rim and verify the center
                # ordinate below, never substitute the end arc's coordinate.
                if target.get("opening_rim"):
                    from .hole_note_print import select_exit_rim

                    select_exit_rim(self, v, target["ref"], target["opening_rim"], index=index)
                    found = True
                elif target.get("wall_half_span_mm") and not target["arc"]:
                    if wall_vertices is None:
                        wall_vertices = list(visible_vertices(self, v))
                    vertex = pick_wall_vertex(wall_vertices, 0 if orient == "h" else 1, target["point"],
                                              target["wall_half_span_mm"], v.ScaleDecimal)
                    data = self.model.SelectionManager.CreateSelectData()
                    data.View = v
                    found = vertex is not None and vertex.Select4(True, data)
                elif extent_datum and target.get("slot_center") and not target.get("slot_rim"):
                    found = select_slot_center(self, v, target["slot_center"])
                else:
                    found = self._select_drawing_entity(v.Name, target["ref"], target["point"], kinds, index, arc=target["arc"])
                if not found:
                    raise OpFailed(f"{target['ref']}: 无法在 {target['point']} mm 处选择被标注要素")
            status = ext.AddOrdinateDimension(dim_type, position[0] * MM, position[1] * MM, 0)
            if status != self._k("swCreateOrdDimErr_Success", 0):
                raise OpFailed(f"{datum_ref}: AddOrdinateDimension status {status}")
        finally:
            self.model.SetPickMode()
            self.model.ClearSelection2(True)

        expected = sorted([(0.0, datum_ref), *((t["value_mm"], t["ref"]) for t in targets)])
        actual = sorted((d["value_mm"], d["name"]) for d in self._native_view_dimensions(v)
                        if d["name"] not in old and d["kind"] == "ordinate" and d["associative"] and d["nominal"])
        if len(actual) != len(expected):
            raise OpFailed(f"{datum_ref}: 计划 {len(expected)} 个关联坐标尺寸，回读 {actual}")
        for (value, ref), (measured, name) in zip(expected, actual):
            if not math.isclose(value, measured, rel_tol=0, abs_tol=0.02):
                raise OpFailed(f"{ref}: 原生坐标尺寸 {name} 实测 {measured:g} mm，计划 {value:g} mm")
        self._set_ordinate_precision(v, expected, actual)
        self.readback.setdefault("native_ordinate_values", {}).setdefault(v.Name, []).extend(value for value, _ in expected)
        dimensions = [{"ref": ref, "name": name, "value_mm": measured}
                      for (_, ref), (measured, name) in zip(expected, actual)]
        self.readback.setdefault("ordinate_groups", {})[view, orient] = dimensions
        return {"dimensions": dimensions}

    def op_retry_hole_tags(self, expected):
        from .hole_tag_retry import retry

        result = self.readback["hole_tag_retry"] = retry(self, expected)
        return result

    def op_record_stepped_slot_bindings(self, ordinates, origin_mm):
        from .stepped_slots import record

        record(self, ordinates, origin_mm)

    def op_verify_plate_identity(self, expected):
        from .plate_identity import record

        return record(self, expected)

    def op_record_plate_drawing(self, groups, centers, table=None, pitches=()):
        from .plate_drawing import record

        from .hole_tag_retry import adjusted

        if table:
            table = adjusted(table, self.readback.get("hole_tag_retry"))
        record(self, groups, centers, table, pitches)

    def op_verify_plate_drawing(self, refresh_sources=(), resize_sources=()):
        from .plate_drawing import verify_current
        from .tube_drawing import verify_saved

        verify_saved(self)
        verify_current(self, refresh_sources=refresh_sources, resize_sources=resize_sources)
        return {key: self.readback[key] for key in ("plate_ordinate_refresh", "plate_finish_refresh") if key in self.readback}

    def _dim_between_edges(self, view: str, ref: str, pts, pos, method: str = "AddDimension2", *, arcs=False,
                           silhouettes=False, vertices=False):
        """激活视图，在图纸坐标 pts（mm）处选中两条边线，AddDimension2 在 pos（mm）放置尺寸；返回显示尺寸对象。
        选不中边线或没生成尺寸时抛 OpFailed（上层按 NON_CRITICAL 处理）；成功的 ref 记入 readback["dim_refs"]。"""
        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"view {view} not on sheet")
        if not pts or len(pts) != 2 or pos is None:
            raise OpFailed(f"{ref}: 规划层没有给出图纸坐标（P1：该视图类型暂未规划，sheet_pts/sheet_pos）")
        self.model.ActivateView(v.Name)
        self.model.ClearSelection2(True)
        try:
            kinds = ("SILHOUETTE",) if silhouettes else ("EDGE",) if arcs else ("EDGE", "SILHOUETTE")
            if vertices:
                kinds = ("VERTEX",)
            for i, (x, y) in enumerate(pts, 1):
                if not self._select_drawing_entity(v.Name, ref, (x, y), kinds, i, arc=arcs):
                    raise OpFailed(f"{ref}: 图纸坐标 ({x:g}, {y:g}) mm 处选不中边线")
            disp = getattr(self.model, method)(pos[0] * MM, pos[1] * MM, 0)
        finally:
            self.model.ClearSelection2(True)
        if disp is None:
            raise OpFailed(f"{ref}: {method} 未生成尺寸（两条边线不能标注，或不在同一视图）")
        self.readback.setdefault("dim_refs", []).append(ref)
        return disp

    def op_angular_dimension(self, view: str, value: float, points, ref: str):
        from .part_drawing_geometry import project_model_points_mm

        native_view = self.views[view]
        projected = project_model_points_mm(self, native_view, points)
        pos = (sum(p[0] for p in projected) / len(projected), min(p[1] for p in projected) - 15.)
        display = self._qi(self._dim_between_edges(view, ref, projected, pos), "DisplayDimension")
        row = self._native_angular_dimension(display, native_view)
        if row and row["associative"] and row["nominal"] and math.isclose(row["value_deg"], value, abs_tol=.001):
            return row
        annotation = self._qi(display.GetAnnotation(), "Annotation")
        if annotation.Select3(False, None):
            self.model.Extension.DeleteSelection2(0)
        raise OpFailed(f"{ref}: native angular dimension does not match {value:g} degrees: {row}")

    def op_tray_hole_diameter(self, view: str, ref: str, value: float, count: int, center=None, silhouettes=None):
        from .part_drawing_geometry import project_model_points_mm

        native = self.views[view]
        prefix = f"{count}×" if count > 1 else ""
        suffix = " 通"
        if center is not None:
            [(x, y)] = project_model_points_mm(self, native, [center])
            anchor = (x - value * native.ScaleDecimal / 2, y)
            return self.op_through_hole_diameter(view, ref, value, anchor, (x - 20., y - 12.), prefix, suffix)

        points = project_model_points_mm(self, native, silhouettes)
        x, y = [sum(axis) / 2 for axis in zip(*points, strict=True)]
        display = self._qi(self._dim_between_edges(view, ref, points, (x - 13., y + 8.), silhouettes=True),
                           "DisplayDimension")
        symbol = prefix + "<MOD-DIAM>"
        self._set_dimension_affixes(display, symbol, suffix)
        row = self._native_view_dimension(display, native)
        if (row and row["kind"] == "diameter" and row["associative"] and row["nominal"]
                and row["prefix"].strip() == symbol and row["suffix"].strip() == suffix.strip()
                and math.isclose(row["value_mm"], value, abs_tol=.001)):
            return row
        self._delete_dimension(display)
        raise OpFailed(f"{ref}: the two native hole silhouettes did not measure {value:g} mm: {row}")

    def op_flat_hole_pitch(self, view: str, ref: str, value: float, centers, radius: float):
        from .part_drawing_geometry import project_model_points_mm

        native = self.views[view]
        a, b = project_model_points_mm(self, native, centers)
        axis = max(range(2), key=lambda i: abs(a[i] - b[i]))
        other = 1 - axis
        if not native.IsFlatPatternView() or abs(a[other] - b[other]) > .01:
            raise OpFailed(f"{ref}: the hole centers must be parallel to a flat-view dimension axis")
        position = [sum(coord) / 2 for coord in zip(a, b, strict=True)]
        position[other] += 12 if axis == 1 else 10
        offset = radius * native.ScaleDecimal
        edges = [(x, y + offset) if axis == 0 else (x + offset, y) for x, y in (a, b)]
        method = "AddHorizontalDimension2" if axis == 0 else "AddVerticalDimension2"
        display = self._qi(self._dim_between_edges(view, ref, edges, position, method, arcs=True), "DisplayDimension")
        row = self._native_view_dimension(display, native)
        references = self._qi(display.GetDimension2(0), "Dimension").ReferencePoints or ()
        ref_points = [tuple(c / MM for c in self._qi(point, "MathPoint").ArrayData) for point in references[:2]]
        candidates = sorted(project_model_points_mm(self, native, ref_points), key=lambda p: p[axis])
        expected = sorted((a, b), key=lambda p: p[axis])
        if (row and row["kind"] == "linear" and row["associative"] and row["nominal"]
                and math.isclose(row["value_mm"], value, abs_tol=.001) and len(candidates) == 2
                and all(math.dist(p, q) < .02 for p, q in zip(candidates, expected, strict=True))):
            return row
        self._delete_dimension(display)
        raise OpFailed(f"{ref}: native dimension did not use the two hole centers at {value:g} mm: {row}")

    def op_formed_hole_pitch(self, view: str, ref: str, value: float, rim_centers, radius: float, position):
        from .part_drawing_geometry import formed_pitch_evidence, visible_circles

        native = self.views[view]
        circles = [item for item in visible_circles(self, native) if math.isclose(item[1], radius, abs_tol=.002)]
        for centers in rim_centers:
            matches = [[item for item in circles if math.dist(item[0], center) <= .002] for center in centers]
            if all(len(items) == 1 for items in matches):
                rims = [items[0] for items in matches]
                break
        else:
            raise OpFailed(f"{ref}: could not locate two distinct visible hole rims in {native.Name}")

        self.model.ActivateView(native.Name)
        self.model.ClearSelection2(True)
        try:
            data = self.model.SelectionManager.CreateSelectData()
            data.View = native
            for index, (_, _, raw) in enumerate(rims, 1):
                if (not self._qi(raw, "Entity").Select4(index > 1, data)
                        or self.model.SelectionManager.GetSelectedObjectCount2(-1) != index):
                    raise OpFailed(f"{ref}: could not select the two hole rims")
            display = self._qi(self.model.AddHorizontalDimension2(position[0] * MM, position[1] * MM, 0.),
                               "DisplayDimension")
        finally:
            self.model.ClearSelection2(True)
        if display is None:
            raise OpFailed(f"{ref}: could not create the formed hole pitch")
        row = self._native_view_dimension(display, native)
        evidence = formed_pitch_evidence(self, native, display, row, value, rims)
        if evidence and (key := evidence["native_id"]):
            self.op_set_custom_properties({TRAY_PITCH_DIMENSION: key})
            properties = self.model.Extension.CustomPropertyManager("")
            if properties.Get6(TRAY_PITCH_DIMENSION, False)[2] != key:
                raise OpFailed(f"{ref}: could not register the native formed hole pitch")
            self.readback.setdefault("dim_refs", []).append(ref)
            return {**row, **evidence}
        self._delete_dimension(display)
        raise OpFailed(f"{ref}: native dimension did not use the two projected hole centers at {value:g} mm: {row}")

    def _verify_formed_hole_pitch(self, key, sheets, dimensions, *, drawing=None):
        from .part_drawing_geometry import formed_pitch_evidence, visible_circles

        candidates = [item for item in dimensions if key and drawing_dimension_id(item["name"]) == key]
        if len(candidates) != 1:
            raise OpFailed(f"{key}: the saved formed hole pitch is missing or ambiguous")
        saved, = candidates

        for sheet in sheets:
            for view in sheet[1:]:
                for raw in view.GetDisplayDimensions() or ():
                    display = self._qi(raw, "DisplayDimension")
                    row = self._native_view_dimension(display, view)
                    if not row or drawing_dimension_id(row["name"]) != key:
                        continue
                    evidence = formed_pitch_evidence(self, view, display, row, saved["value_mm"],
                                                     list(visible_circles(self, view)))
                    if (not evidence or saved["name"] != row["name"] or saved["view"] != row["view"]
                            or not saved["nominal"] or saved["kind"] != "linear"):
                        raise OpFailed(f"{key}: the saved formed hole pitch does not reference two projected hole centers")
                    if drawing is not None:
                        from .part_drawing_geometry import printable_nominal

                        name = sheet[0].GetName2()
                        nominal = printable_nominal(self, display, drawing, name)
                        if not nominal or not math.isclose(float(nominal["text"].replace(",", ".").replace("−", "-")),
                                                            saved["value_mm"], rel_tol=0, abs_tol=.001):
                            raise OpFailed(f"{key}: missing or incorrect formed pitch display text")
                        saved.update(sheet=name, print_nominal=nominal)
                    saved.update(evidence)
                    return
        raise OpFailed(f"{key}: the saved formed hole pitch is missing")

    def op_model_edge_dimension(self, view: str, ref: str, value: float, points, position, orient: str, axis: str | None,
                                silhouettes=None, sharp_edges=None):
        from .part_drawing_geometry import create_virtual_sharp, project_model_points_mm, select_model_line_edges

        native = self.views[view]
        edge_type = self._k("swSelEDGES", 1)
        expected_types = [edge_type, edge_type]
        self.model.ActivateView(native.Name)
        self.model.ClearSelection2(True)
        toggle = self._const(["swInputDimValOnCreate"]) if sharp_edges else None
        previous_prompt = self.sw.GetUserPreferenceToggle(toggle) if toggle is not None else None
        try:
            if sharp_edges:
                pick = create_virtual_sharp(self, native, sharp_edges, points[1])
                select_model_line_edges(self, native, points[:1])
                if not self._select_drawing_entity(native.Name, ref, pick, ("SKETCHPOINT",), 2):
                    raise OpFailed(f"{ref}: could not select the constrained virtual sharp")
                expected_types[1] = self._k("swSelSKETCHPOINTS", 11)
                if toggle is not None:
                    self.sw.SetUserPreferenceToggle(toggle, False)
            elif silhouettes:
                picks = project_model_points_mm(self, native, silhouettes)
                for i, pick in enumerate(picks, 1):
                    if not self._select_drawing_entity(native.Name, ref, pick, ("SILHOUETTE",), i):
                        raise OpFailed(f"{ref}: could not select the two hole contours")
                if self._qi(self.model, "DrawingDoc").InsertCenterLine2() is None:
                    raise OpFailed(f"{ref}: could not create the hole centerline")
                self.model.ClearSelection2(True)
                select_model_line_edges(self, native, points[:1])
                [center] = project_model_points_mm(self, native, points[1:])
                if not self._select_drawing_entity(native.Name, ref, center, ("CENTERLINE",), 2):
                    raise OpFailed(f"{ref}: could not select the native hole centerline")
                expected_types[1] = self._k("swSelCENTERLINES", 103)
            else:
                select_model_line_edges(self, native, points, "xyz".index(axis[-1]))
            method = {"h": "AddHorizontalDimension2", "v": "AddVerticalDimension2", "aligned": "AddDimension2"}[orient]
            display = self._qi(getattr(self.model, method)(position[0] * MM, position[1] * MM, 0.), "DisplayDimension")
        finally:
            self.model.ClearSelection2(True)
            if toggle is not None:
                self.sw.SetUserPreferenceToggle(toggle, previous_prompt)
            if sharp_edges:
                self._qi(self.model, "DrawingDoc").EditSheet()
        if display is None:
            raise OpFailed(f"{ref}: could not dimension the selected geometry")
        row = self._native_view_dimension(display, native)
        targets = self._qi(display.GetAnnotation(), "Annotation").GetAttachedEntityTypes() or ()
        driven = not sharp_edges or self._qi(display.GetDimension2(0), "Dimension").DrivenState == self._k("swDimensionDriven", 1)
        if (row and row["kind"] == "linear" and row["associative"] and row["nominal"]
                and driven and sorted(targets) == sorted(expected_types) and math.isclose(row["value_mm"], value, abs_tol=.001)):
            return row
        self._delete_dimension(display)
        raise OpFailed(f"{ref}: attached dimension did not measure {value:g} mm: {row}, targets {targets}")

    def op_edge_distance(self, view, ref, value, points, position, deviations, axis, midplane=None):
        from .section_floor_dimension import create

        return create(self, view, ref, value, points, position, deviations, axis=axis, projected=True, midplane=midplane)

    def op_groove_width_dimension(self, view, ref, value, points, position, deviations, axis):
        from .section_floor_dimension import create

        return create(self, view, ref, value, points, position, deviations, axis=axis)

    def op_section_floor_dimension(self, view, ref, value, points, position, deviations):
        from .section_floor_dimension import create

        return create(self, view, ref, value, points, position, deviations)

    def _delete_dimension(self, display):
        from .assembly_drawing import discard_dimension

        try:
            discard_dimension(self, self._qi(display, "DisplayDimension"))
        finally:
            self.model.ClearSelection2(True)

    def op_overall_dimension(self, view: str, axis: str, value: float, ref: str = "", pts=None, pos=None, orient=None,
                             prefix: str = "", suffix: str = "", pitch: bool = False, assembly_extent: bool = False,
                             deviations=None, verify_nominal: bool = False, part_extent: bool = False, flat_bend_span=None,
                             flat_edge_midpoint: bool = False, shaft_end_rims: bool = False, plus_minus_mm=None,
                             disc_rim: bool = False, assembly_rim_path: str | None = None, required: bool = False,
                             section_vertices: bool = False, projected_rim=None, tube_rims=None):
        method = {"h": "AddHorizontalDimension2", "v": "AddVerticalDimension2"}.get(orient, "AddDimension2")
        saved_flat = view == "flat_pattern" and "native_flat_bend_view" in self.readback
        flat_bend = saved_flat and flat_bend_span is not None
        linear = pitch or ref in OVERALL_REFS
        retry_extents = ref in OVERALL_REFS and not assembly_extent and orient in ("h", "v") and pos is not None
        verify_nominal = verify_nominal or plus_minus_mm is not None or bool(saved_flat and ref in ("flat_w", "flat_h"))
        if tube_rims:
            from .hole_note_print import select_exit_rim

            native = self.views[view]
            if not pitch or len(tube_rims) != 2 or not self.model.ActivateView(native.Name):
                raise OpFailed(f"{ref}: cannot activate tube pitch view")
            self.model.ClearSelection2(True)
            try:
                for index, rim in enumerate(tube_rims, 1):
                    select_exit_rim(self, native, ref, rim, index=index)
                disp = getattr(self.model, method)(pos[0]*MM, pos[1]*MM, 0.)
            finally:
                self.model.ClearSelection2(True)
            if disp is None:
                raise OpFailed(f"{ref}: failed to dimension tube pitch")
            self.readback.setdefault("dim_refs", []).append(ref)
        elif flat_bend:
            from .part_drawing_geometry import select_bend

            native = self.views[view]
            self.model.ActivateView(native.Name)
            self.model.ClearSelection2(True)
            try:
                midpoint = select_bend(self, native, ref, pts, orient, value, flat_bend_span)
                pos = (midpoint, pos[1]) if orient == "h" else (pos[0], midpoint)
                disp = getattr(self.model, method)(pos[0] * MM, pos[1] * MM, 0.)
            finally:
                self.model.ClearSelection2(True)
            if disp is None:
                raise OpFailed(f"{ref}: SolidWorks could not dimension the selected geometry")
            verify_nominal = True
        elif projected_rim:
            from .part_drawing_geometry import select_projected_rim

            # DiameterDimension can double the projected value on a side view.
            if not disc_rim or orient != "h" or not math.isclose(projected_rim["diameter_mm"], value, abs_tol=.001):
                raise OpFailed(f"{ref}: invalid projected end diameter")

            native = self.views[view]
            self.model.ActivateView(native.Name)
            self.model.ClearSelection2(True)
            try:
                select_projected_rim(self, native, projected_rim)
                disp = getattr(self.model, method)(pos[0]*MM, pos[1]*MM, 0.)
            finally:
                self.model.ClearSelection2(True)
            if disp is None:
                raise OpFailed(f"{ref}: cannot dimension the projected cylinder")
            part_extent = verify_nominal = True
        elif part_extent:
            extent_options = {"shaft_end_rims": True} if shaft_end_rims else {}
            try:
                disp = self._part_extent_dimension(view, ref, orient, pos, value, method, **extent_options)
            except OpFailed:
                if not shaft_end_rims or not pts:
                    raise
                disp = self._dim_between_edges(view, ref, pts, pos, method)
            verify_nominal = True
        elif assembly_extent and orient in ("h", "v") and pts and len(pts) == 2 and pos is not None:
            from .assembly_drawing import overall_dimension

            disp = overall_dimension(self, view, ref, pts, pos, orient, value, rim_path=assembly_rim_path)
        else:
            if saved_flat and flat_edge_midpoint:
                from .part_drawing_geometry import flat_outline_pick_points

                pts = flat_outline_pick_points(self, self.views[view], pts, orient)
            try:
                if section_vertices:
                    disp = self._dim_between_edges(view, ref, pts, pos, method, vertices=True)
                else:
                    disp = self._dim_between_edges(view, ref or f"overall_{axis}", pts, pos, method, arcs=pitch)
            except OpFailed:
                if ref not in OVERALL_REFS or assembly_extent or orient not in ("h", "v") or pos is None:
                    raise
                if shaft_end_rims:
                    disp = self._part_extent_dimension(view, ref, orient, pos, value, method, shaft_end_rims=True)
                else:
                    disp = self._part_extent_dimension(view, ref, orient, pos, value, method)
                part_extent = verify_nominal = True
        self._set_dimension_affixes(disp, prefix, suffix)
        if linear or deviations is not None or verify_nominal:
            def read_dimension(display):
                row = self._native_view_dimension(display, self.views[view])
                match = (row and (row.get("projected_diameter") if disc_rim else not linear or row["kind"] == "linear")
                         and row["associative"]
                         and row["nominal"] and math.isclose(row["value_mm"], value, abs_tol=0.001))
                return row, match

            row, match = read_dimension(disp)
            if not match and (shaft_end_rims or retry_extents) and not part_extent:
                # Two section edges can create an angle even when SW reports
                # a successful AddHorizontalDimension2. Rebind to true extremes.
                self._delete_dimension(disp)
                disp = self._part_extent_dimension(view, ref, orient, pos, value, method, shaft_end_rims=shaft_end_rims)
                self._set_dimension_affixes(disp, prefix, suffix)
                part_extent = True
                row, match = read_dimension(disp)
            if not match:
                self._delete_dimension(disp)
                raise OpFailed(f"{ref}: native dimension does not match the specified {value:g} mm: {row}")
        if (part_extent or flat_bend) and ref not in self.readback.get("dim_refs", ()):
            self.readback.setdefault("dim_refs", []).append(ref)
        if deviations is not None:
            lower, upper = deviations
            if not self._set_bilateral(disp, upper, lower, ref):
                raise OpFailed(f"{ref}: native tolerance could not be set")
            tolerance = self._qi(self._qi(disp.GetDimension2(0), "Dimension").Tolerance, "DimensionTolerance")
            read_lower, read_upper = tolerance.GetMinValue() / MM, tolerance.GetMaxValue() / MM
            if (int(tolerance.Type) != self._k("swTolBILAT", 2)
                    or not math.isclose(read_lower, lower, abs_tol=0.0001)
                    or not math.isclose(read_upper, upper, abs_tol=0.0001)):
                raise OpFailed(f"{ref}: native deviations ({read_lower:g}, {read_upper:g}) do not match {deviations}")
            if ref not in OVERALL_REFS:
                return {**row, "deviations_mm": [read_lower, read_upper]}
            from .section_floor_dimension import _digits

            keep = self._k("swDoNotChangePrecisionSetting", -1)
            display = self._qi(disp, "DisplayDimension")
            if display.SetPrecision3(_digits((value,)), keep, _digits(deviations), keep) != 0:
                raise OpFailed(f"{ref}: could not set native deviation precision")
            row = self._native_view_dimension(display, self.views[view])
            if not row or row.get("deviations_mm") != list(deviations):
                raise OpFailed(f"{ref}: native limits or precision do not match {deviations}")
            verify_nominal = True
        if plus_minus_mm is not None:
            from .section_floor_dimension import _digits

            keep = self._k("swDoNotChangePrecisionSetting", -1)
            display = self._qi(disp, "DisplayDimension")
            pivot_depth = (required and ref == "pivot_depth" and view == "front" and axis == "x"
                           and orient == "h" and row.get("kind") == "linear" and not prefix)
            if ((ref not in OVERALL_REFS and not pivot_depth and not (required and row.get("projected_diameter")))
                    or not self._set_bilateral(display, plus_minus_mm, -plus_minus_mm, ref, symmetric=True)
                    or display.SetPrecision3(_digits((value,)), keep, _digits((plus_minus_mm,)), keep) != 0):
                raise OpFailed(f"{ref}: could not set the native symmetric tolerance")
            row = self._native_view_dimension(display, self.views[view])
            if not row or row.get("plus_minus_mm") != plus_minus_mm:
                raise OpFailed(f"{ref}: native tolerance or precision does not match ±{plus_minus_mm:g} mm")
        if pitch:
            name = disp.GetDimension2(0).FullName
            self.readback.setdefault("pitch_dimensions", {})[ref] = name
        elif ref in OVERALL_REFS or view == "flat_pattern" and is_flat_dimension(ref):
            dim = disp.GetDimension2(0)
            identity = drawing_dimension_id(dim.FullName) if dim is not None else None
            if identity is None:
                raise OpFailed(f"SolidWorks did not identify the native {ref} dimension")
            key = "overall_dimension_bindings" if ref in OVERALL_REFS else "flat_dimension_bindings"
            self.readback.setdefault(key, {})[ref] = {"role": view, "view": self.views[view].Name, "id": identity}
        return row if verify_nominal else {"value": value}

    def _part_extent_dimension(self, view, ref, orient, pos, value, method, *, shaft_end_rims=False):
        from .part_drawing_geometry import select_extents, select_shaft_end_rims

        native = self.views[view]
        self.model.ActivateView(native.Name)
        self.model.ClearSelection2(True)
        try:
            if shaft_end_rims:
                select_shaft_end_rims(self, native, value, axis=1 if orient == "v" else 0)
            else:
                select_extents(self, native, orient, pos, value)
            display = getattr(self.model, method)(pos[0] * MM, pos[1] * MM, 0.)
        finally:
            self.model.ClearSelection2(True)
        if display is None:
            raise OpFailed(f"{ref}: SolidWorks could not dimension the projected part extremes")
        return display

    def op_record_tube_rows(self, recipe):
        from .tube_drawing import record

        record(self, recipe)

    def op_record_overall_dimension_bindings(self):
        bindings = self.readback.get("overall_dimension_bindings", {})
        self.op_set_custom_properties({OVERALL_BINDINGS: json.dumps(bindings, separators=(",", ":"))})
        properties = self.model.Extension.CustomPropertyManager("")
        if json.loads(properties.Get6(OVERALL_BINDINGS, False)[2]) != bindings:
            raise OpFailed("SolidWorks did not save the native overall dimension bindings")
        return {"recorded": len(bindings)}

    def _set_ordinate_precision(self, view, expected, actual):
        """Preserve fractional coordinates such as a centred groove's half-width."""
        from .section_floor_dimension import _digits

        required = {}
        for (value, ref), (measured, name) in zip(expected, actual, strict=True):
            precision = _digits((value,))
            if 2 < precision <= 6:
                if not math.isclose(value, measured, rel_tol=0, abs_tol=.49 * 10**-precision):
                    raise OpFailed(f"{ref}: measured ordinate {measured} cannot print as {value}")
                required[name] = precision
        if not required:
            return
        keep = self._k("swDoNotChangePrecisionSetting", -1)
        for raw in view.GetDisplayDimensions() or ():
            display = self._qi(raw, "DisplayDimension")
            dim = self._qi(display.GetDimension2(0), "Dimension")
            if dim is None or dim.FullName not in required:
                continue
            digits = required.pop(dim.FullName)
            if display.SetPrecision3(digits, keep, keep, keep) != 0:
                raise OpFailed(f"{dim.FullName}: could not set ordinate precision")
            precision = display.GetPrimaryPrecision2
            if (precision() if callable(precision) else precision) != digits:
                raise OpFailed(f"{dim.FullName}: wrong ordinate precision")
        if required:
            raise OpFailed(f"missing ordinate dimensions: {sorted(required)}")

    def op_record_sheet_metal_dimensions(self):
        groups = [{"role": role, "view": self.views[role].Name, "axis": VIEW_AXES[role]["hv".index(orient)],
                   "members": {row["ref"]: drawing_dimension_id(row["name"]) for row in members}}
                  for (role, orient), members in self.readback.get("ordinate_groups", {}).items()]
        flat = self.readback.get("flat_dimension_bindings", {})
        data = {"flat": flat, "ordinates": groups}
        self.op_set_custom_properties({SHEET_METAL_DIMENSION_BINDINGS: json.dumps(data, separators=(",", ":"))})
        properties = self.model.Extension.CustomPropertyManager("")
        if json.loads(properties.Get6(SHEET_METAL_DIMENSION_BINDINGS, False)[2]) != data:
            raise OpFailed("SolidWorks did not save the native sheet-metal dimension bindings")
        return {"flat_dimensions": len(flat), "ordinate_groups": len(groups)}

    def _set_dimension_affixes(self, display, prefix: str, suffix: str):
        # swDimensionTextAll turns off ShowDimensionValue.
        if prefix:
            display.SetText(self._k("swDimensionTextPrefix", 1), prefix)
        if suffix:
            display.SetText(self._k("swDimensionTextSuffix", 2), suffix)

    def _view_sketch_points(self, view, sheet_points):
        transform = self._qi(view.GetSketch(), "Sketch").ModelToSketchTransform
        return [self.math.CreatePoint([x * MM, y * MM, 0]).MultiplyTransform(transform).ArrayData
                for x, y in sheet_points]

    @staticmethod
    def _match_scale(view, parent, name: str):
        """SolidWorks 新建剖视图可能跟图纸比例走；同一张图上的投影必须一样大。"""
        scale = parent.ScaleDecimal
        if math.isclose(view.ScaleDecimal, scale, rel_tol=0, abs_tol=1e-6):
            return
        view.UseSheetScale = False
        view.ScaleDecimal = scale
        if not math.isclose(view.ScaleDecimal, scale, rel_tol=0, abs_tol=1e-6):
            raise OpFailed(f"{name}: SolidWorks did not keep the parent view scale {scale:g}")

    def op_section_cut(self, view: str, parent: str, label: str, kind: str, points, center, *,
                       exclude_components=(), hide_label=False, required=False):
        """父视图中画剖切折线（图纸坐标），选中后生成剖视图并放到 center；剖视图登记为 view（后续尺寸/注释挂在它上面）。"""
        if exclude_components or hide_label:
            raise OpFailed(f"unsupported assembly section scope: exclude={exclude_components}, hide_label={hide_label}")
        pv = self.views.get(parent)
        if pv is None:
            raise OpFailed(f"parent view {parent} not on sheet")
        if not self.model.ActivateView(pv.Name) and required:
            raise OpFailed(f"section {label}: could not activate parent view {parent}")
        sm = self.model.SketchManager
        local = self._view_sketch_points(pv, points)
        segs = []
        for a, b in zip(local, local[1:]):
            seg = sm.CreateLine(*a[:3], *b[:3])
            if seg is None:
                raise OpFailed("cut line CreateLine failed")
            segs.append(seg)
        self.model.ClearSelection2(True)
        for sg in segs:
            if not sg.Select4(True, None) and required:
                raise OpFailed(f"section {label}: could not select the planned cut line")
        # A horizontal cut in the top view defaults to a front section with model Z down.
        opts = self._k("swCreateSectionView_ChangeDirection", 4) if view == "front" and parent == "top" else 0
        sv = self.model.CreateSectionViewAt5(center[0] * MM, center[1] * MM, 0, label, opts, None, 0)
        if sv is None:
            raise OpFailed(f"CreateSectionViewAt5 failed（{kind}；阶梯剖需折线首尾在零件外）")
        self._match_scale(sv, pv, f"section {label}")
        if opts:
            # Reversing the cut keeps the old view origin, so the visible outline can shift vertically.
            _, bottom, _, top = sv.GetOutline()
            delta = center[1] * MM - (bottom + top) / 2
            if abs(delta) > .25 * MM:
                x, y = sv.Position
                sv.Position = self.win32.VARIANT(self.pythoncom.VT_ARRAY | self.pythoncom.VT_R8, (x, y + delta))
                self.model.EditRebuild3()
                _, bottom, _, top = sv.GetOutline()
                if abs(center[1] * MM - (bottom + top) / 2) > .25 * MM:
                    raise OpFailed(f"section {label} could not be aligned vertically to its planned position")
        self.views[view] = sv
        self.readback.setdefault("sections", []).append(label)
        return {"name": sv.Name, "segments": len(segs), "direction_reversed": bool(opts)}

    def op_broken_out_section(self, view: str, label: str, points, depth: float, *, required=False):
        """局部剖：在视图中画封闭轮廓（图纸坐标）、选中后 CreateBreakOutSection。"""
        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"view {view} not on sheet")
        self.model.ActivateView(v.Name)
        sm = self.model.SketchManager
        # View sketches use their own translated, rotated and scaled coordinates.
        local = self._view_sketch_points(v, points)
        ring = local + [local[0]]
        segs = []
        for a, b in zip(ring, ring[1:]):
            seg = sm.CreateLine(*a[:3], *b[:3])
            if seg is None:
                raise OpFailed("break-out profile CreateLine failed")
            segs.append(seg)
        self.model.ClearSelection2(True)
        for sg in segs:
            sg.Select4(True, None)
        ok = self.model.CreateBreakOutSection(depth * MM)
        if not ok:
            raise OpFailed("CreateBreakOutSection failed（轮廓需封闭且在视图内）")
        self.readback.setdefault("sections", []).append(label)
        return {"segments": len(segs), "depth_mm": depth}

    def op_detail_view(self, label: str, parent: str, circle, center, scale):
        """局部放大图：父视图中画圆（图纸坐标 mm）→ 选中 → IDrawingDoc.CreateDetailViewAt4 放到 center；
        锯齿轮廓（JaggedOutline）近似 GB/T 4458.1 的波浪线边界。登记为 views["detail:<label>"]。"""
        pv = self.views.get(parent)
        if pv is None:
            raise OpFailed(f"parent view {parent} not on sheet")
        self.model.ActivateView(pv.Name)
        cx, cy, r = circle
        c = self.model.SketchManager.CreateCircleByRadius(cx * MM, cy * MM, 0, r * MM)
        if c is None:
            raise OpFailed("detail circle CreateCircleByRadius failed")
        self.model.ClearSelection2(True)
        c.Select4(False, None)
        # TODO(实机核对): CreateDetailViewAt4(X, Y, Z, Style, Scale1, Scale2, LabelIn, Showtype, FullOutline,
        #   JaggedOutline, NoOutline, ShapeIntensity)；swDetViewStyle_e / swDetCircleShowType_e 取值
        style = self._k("swDetViewSTANDARD", 0)
        show = self._k("swDetCircleCIRCLE", 0)
        dv = self.model.CreateDetailViewAt4(center[0] * MM, center[1] * MM, 0, style, float(scale[0]), float(scale[1]),
                                            label, show, False, True, False, 3)
        if dv is None:
            raise OpFailed(f"CreateDetailViewAt4 failed（局部放大 {label}）")
        self.views[f"detail:{label}"] = dv
        self.readback.setdefault("details", []).append(label)
        return {"name": dv.Name, "scale": f"{scale[0]}:{scale[1]}"}

    # 移出断面图只显示切面（断面），候选枚举名按类型库实际名称查找。TODO(实机核对): swCreateSectionViewAtOptions_e 成员名
    SURFACE_CUT_NAMES = ("swCreateSectionView_DisplayOnlySurfaceCut", "swCreateSectionView_DisplaySurfaceCut",
                         "swCreateSectionView_PartialSection")

    def op_section_view(self, label: str, parent: str, z: float, center, points=None):
        """轴类移出断面图：主视图上画垂直轴线的剖切线（图纸坐标）→ 选中 → CreateSectionViewAt5（只显示切面）
        → 解除与父视图的对齐 → 移到规划位置（断面图在主视图下方、剖切位置正下方）。登记为 views["section:<label>"]。"""
        pv = self.views.get(parent)
        if pv is None:
            raise OpFailed(f"parent view {parent} not on sheet")
        if not points or len(points) != 2:
            raise OpFailed(f"section {label}: 规划没有给出剖切线图纸坐标")
        self.model.ActivateView(pv.Name)
        (ax, ay), (bx, by) = points
        seg = self.model.SketchManager.CreateLine(ax * MM, ay * MM, 0, bx * MM, by * MM, 0)
        if seg is None:
            raise OpFailed("section line CreateLine failed")
        self.model.ClearSelection2(True)
        seg.Select4(True, None)
        opts = self._const(self.SURFACE_CUT_NAMES) or 0
        sv = self.model.CreateSectionViewAt5(center[0] * MM, center[1] * MM, 0, label[0], opts, None, 0)
        if sv is None:
            raise OpFailed(f"CreateSectionViewAt5 failed（断面 {label}）")
        self._match_scale(sv, pv, f"section {label}")
        moved = True
        try:  # 剖视图默认与剖切线正交对齐（会跑到主视图右侧同一高度）；断面图按 GB 可移出放置
            sv.RemoveAlignment()  # TODO(实机核对): IView.RemoveAlignment
            sv.Position = (center[0] * MM, center[1] * MM)
        except Exception:  # noqa: BLE001  移不动只影响位置，断面本身已生成
            moved = False
        self.views[f"section:{label}"] = sv
        self.readback.setdefault("sections", []).append(label)
        return {"name": sv.Name, "surface_cut_option": opts, "moved": moved}

    def _set_fit(self, disp, code: str, ref: str) -> bool:
        """尺寸公差设为"配合 + 公差"：SW 按自带 ISO 286 表算偏差并叠写在代号后（与预览一致）。
        大写为孔、小写为轴。失败返回 False，由调用方退回文字后缀。"""
        try:
            dim = disp.GetDimension2(0)
            tol = dim.Tolerance
            # TODO(实机核对): swTolType_e.swTolFITWITHTOL 的取值（常量表缺失时用 9）
            tol.Type = self._k("swTolFITWITHTOL", 9)
            ok = tol.SetFitValues(code if code[0].isupper() else "", code if code[0].islower() else "")
            return ok is not False
        except Exception:  # noqa: BLE001
            self.readback.setdefault("dim_fit_failed", []).append(ref)
            return False

    def _set_bilateral(self, disp, upper: float, lower: float, ref: str, *, symmetric=False) -> bool:
        """设置原生双向或对称偏差，单位 mm → m。"""
        try:
            tol = self._qi(self._qi(disp.GetDimension2(0), "Dimension").Tolerance, "DimensionTolerance")
            tol.Type = self._k("swTolSYMMETRIC", 4) if symmetric else self._k("swTolBILAT", 2)
            lo, hi = lower * MM, upper * MM
            try:
                if tol.SetValues2(lo, hi, self._k("swSetValue_InThisConfiguration", 1), None):
                    return True
            except (AttributeError, TypeError, getattr(self.pythoncom, "com_error", OSError)):
                pass
            return bool(tol.SetValues(lo, hi))
        except Exception:  # noqa: BLE001
            self.readback.setdefault("dim_tol_failed", []).append(ref)
            return False

    def op_shaft_dimension(self, view: str, kind: str, text: str, at, ref: str, pts=None, pos=None, orient=None,
                           arc_end=None, managed=None, expected=None, hide_text=False, deviations=None, lock_position=False,
                           bore_rims=None, required=False):
        """轴类尺寸：线性（轴段长/总长/键槽长与定位）= 选两条垂直边线；直径 = 选上下两条轮廓线，
        再用文字覆盖成 Φ + 公差带（text 如 Φ20k6），不依赖公差枚举。
        断面图槽宽 6N9 同样用后缀覆盖；arc_end = [第 1 点, 第 2 点] 的圆弧条件（"max" = 量到圆的远端，用于 d−t）。"""
        method = "AddDimension2"
        if deviations is not None or lock_position:
            method = "AddVerticalDimension2"
        elif managed or expected is not None:
            method = {"h": "AddHorizontalDimension2", "v": "AddVerticalDimension2"}.get(orient, method)
        disp = None
        if bore_rims:
            from .part_drawing_geometry import place_shaft_bore_depth, record_shaft_bore_depth

            disp = place_shaft_bore_depth(self, view, ref, pts, pos, method, bore_rims, expected)
            record_shaft_bore_depth(self, self.views[view], disp, ref, expected)
        else:
            disp = self._dim_between_edges(view, ref, pts, pos, method)
        if lock_position:
            disp = self._qi(disp, "DisplayDimension")
            ann = self._qi(disp.GetAnnotation(), "Annotation")
            if not ann.SetPosition2(pos[0] * MM, pos[1] * MM, 0.):
                raise OpFailed(f"{ref}: could not place the hidden bore diameter at the planned position")
        if deviations is not None:
            from .shaft_diameter_tolerance import set_numeric_diameter

            if hide_text:
                raise OpFailed(f"{ref}: numeric shaft diameter needs visible native dimension text")
            upper_outline = max(point[1] for point in pts) if pts else None
            top_mm = upper_outline if pos is not None and upper_outline is not None and pos[1] > upper_outline else None
            result = set_numeric_diameter(self, self.views[view], disp, ref, expected, deviations, top_mm=top_mm)
            if managed is None:
                return result
        if managed is not None:
            from .shaft_drawing import dimension_key, format_dimension

            native = disp.GetDimension2(0)
            if native is None or not math.isclose(native.SystemValue / MM, expected, rel_tol=0,
                                                  abs_tol=.001 if managed.get("solid_pair") else .02):
                raise OpFailed(f"SolidWorks shaft dimension {ref} does not measure the planned value")
            key = dimension_key(native)
            format_dimension(self, disp, native, managed, expected, write=True)
            self.readback.setdefault("shaft_dimensions", {})[ref] = {**managed, "native": key}
            return {"dimension": key}
        if expected is not None:
            row = self._native_view_dimension(disp, self.views[view])
            if not row or not row["associative"] or not row["nominal"] or not math.isclose(row["value_mm"], expected, abs_tol=.001):
                self._delete_dimension(disp)
                raise OpFailed(f"{ref}: native dimension does not match the specified {expected:g} mm: {row}")
        if arc_end:
            conds = {"center": ("swArcEndCondition_Center",), "min": ("swArcEndCondition_Min",),
                     "max": ("swArcEndCondition_Max",)}
            defaults = {"center": 1, "min": 2, "max": 3}  # TODO(实机核对): swArcEndCondition_e 取值
            for i, c in enumerate(arc_end):
                if not c:
                    continue
                try:  # IDisplayDimension.SetArcEndCondition(Index 1/2, Condition)
                    disp.SetArcEndCondition(i + 1, self._const(conds[c]) or defaults[c])
                except Exception:  # noqa: BLE001
                    self.readback.setdefault("dim_arc_failed", []).append(ref)
        if hide_text:  # 直径尺寸引出标注：数值文字由折线上的注释写，尺寸本身只留尺寸线与箭头
            try:  # TODO(实机核对) swDimensionTextAll 覆盖为空格后是否只剩尺寸线
                disp.SetText(self._k("swDimensionTextAll", 0), " ")
            except Exception:  # noqa: BLE001
                self.readback.setdefault("dim_hide_failed", []).append(ref)
            return {"text": text, "hidden": True}
        if re.match(r"^\(\s*[0-9.]+\s*\)$", text):  # 参考尺寸（封闭链的开口环）：加括号显示
            try:
                disp.ShowParenthesis = True
            except Exception:  # noqa: BLE001
                self.readback.setdefault("dim_paren_failed", []).append(ref)
            return {"text": text, "reference": True}
        m = re.match(r"^\s*([Φφ⌀]?)\s*[0-9.]+\s*(.*)$", text)
        suffix = (m.group(2) if m else "").strip()
        prefix = "<MOD-DIAM>" if kind == "diameter" else ""
        fm = re.match(r"^([A-Za-z]{1,2}\d{1,2})\(([^/]+)/([^)]+)\)$", suffix)
        bm = re.match(r"^\(\s*([+-]?[0-9.]+)\s*/\s*([+-]?[0-9.]+)\s*\)$", suffix)  # 只有极限偏差（如槽深 20(0/-0.2)）
        if fm and self._set_fit(disp, fm.group(1), ref):  # SW 自带配合公差：显示代号 + 上下叠写偏差
            suffix = ""
        elif fm:
            suffix = f"{fm.group(1)}({fm.group(2)}/{fm.group(3)})"
        elif bm and self._set_bilateral(disp, float(bm.group(1)), float(bm.group(2)), ref):
            suffix = ""
        self._set_dimension_affixes(disp, prefix, suffix)
        return {"text": text}

    def op_view_line(self, view: str, points, style: str = "CENTER", weight: str = "thick", ref: str = ""):
        """视图草图中画一段直线（图纸坐标 mm），设线型/线宽（局部热处理粗点画线等）。"""
        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"view {view} not on sheet")
        self.model.ActivateView(v.Name)
        (ax, ay), (bx, by) = points
        seg = self.model.SketchManager.CreateLine(ax * MM, ay * MM, 0, bx * MM, by * MM, 0)
        if seg is None:
            raise OpFailed("view line CreateLine failed")
        self.model.ClearSelection2(True)
        seg.Select4(False, None)
        styled = True
        try:  # TODO(实机核对): IModelDoc2.SetLineStyle("CENTER") 线型名；SetLineWidth 取 swLineWeights_e（粗 = swLW_THICK）
            self.model.SetLineStyle(style)
            self.model.SetLineWidth(self._k("swLW_THICK", 2) if weight == "thick" else self._k("swLW_THIN", 0))
        except Exception:  # noqa: BLE001  线型设置失败只影响外观
            styled = False
        self.model.ClearSelection2(True)
        return {"ref": ref, "styled": styled}

    def op_centered_slot_grid(self, grid, dimensions):
        from .slot_grid import insert

        return insert(self, grid, dimensions)

    def op_face_notes(self, notes, frame_left):
        from .face_notes import insert

        insert(self, notes, frame_left)
        self.readback["planned_face_notes"] = notes
        return {"count": len(notes)}

    def op_leader_note(self, view: str, text: str, at_model, ref: str, text_pos=None, anchor=None, angle=0,
                       exit_rim=None, corner=None, opening_rim=None, required=False):
        v = self.views.get(view)
        if v is None:
            raise OpFailed(f"view {view} not on sheet")
        if view == "flat_pattern" and ref.startswith("bend") and self.readback.get("native_flat_bend_view") == v.Name:
            # The native bend direction is relative to the displayed side of the blank.
            return {"native_bend_note": True}
        if not self.model.ActivateView(v.Name) and required:
            raise OpFailed(f"{ref}: could not activate leader view {view}")
        # 先选模型边，带锚点的注释必须关联。短倒角直接选定实体，避免邻边误选。
        self.model.ClearSelection2(True)
        attached = False
        if corner:
            from .view_dimensions import select_corner

            select_corner(self, v, ref, anchor, corner)
            attached = True
        elif anchor is not None:
            try:
                attached = bool(self.model.Extension.SelectByID2("", "EDGE", anchor[0] * MM, anchor[1] * MM, 0,
                                                                  False, 0, None, 0))
            except Exception:  # noqa: BLE001
                attached = False
        if exit_rim or opening_rim:
            from .hole_note_print import select_exit_rim

            select_exit_rim(self, v, ref, exit_rim or opening_rim)
            attached = True
        note = self.model.InsertNote(text)
        if note is None:
            raise OpFailed("InsertNote failed")
        ann = self._qi(note.GetAnnotation(), "Annotation")
        if text_pos is not None:  # 规划层排好的位置（图纸 mm）
            ann.SetPosition2(text_pos[0] * MM, text_pos[1] * MM, 0)
        else:
            pos = v.Position  # 视图中心（图纸坐标，m）
            ann.SetPosition2(pos[0] + 0.03, pos[1] + 0.02, 0)
        if angle:  # 竖写（展开图竖直折弯线旁的折弯说明）：INote.Angle 为弧度
            try:
                note.Angle = math.radians(angle)
            except Exception:  # noqa: BLE001
                self.readback.setdefault("note_angle_failed", []).append(ref)
        if attached:
            attached = bool(ann.GetLeaderCount() and self._native_annotation_targets(ann))
        if attached:
            self.readback["leaders_attached"] = self.readback.get("leaders_attached", 0) + 1
        self.readback.setdefault("notes", []).append(ref)
        if "背面沉孔" in text or exit_rim:
            self.readback.setdefault("reverse_counterbore_bindings", []).append(
                {"ref": ref, "role": view, "view": v.Name, "name": ann.GetName()})
        if exit_rim and not attached:
            raise OpFailed(f"{ref}: reverse leader did not attach to the exit rim")
        if anchor is not None and not attached:
            raise OpFailed(f"{ref}: 无法附着引线到图纸坐标 ({anchor[0]:g}, {anchor[1]:g}) mm")
        if opening_rim:
            from .hole_note_print import _leader_circle, _matches_rim

            actual = _leader_circle(self, ann)
            if not _matches_rim(actual, opening_rim):
                raise OpFailed(f"{ref}: leader is not bound to the planned cavity opening")
            return {"attached": attached, "opening_rim": actual}
        return {"attached": attached}

    def op_through_hole_diameter(self, view: str, ref: str, diameter: float, anchor, position, prefix: str, suffix: str,
                                 deviations=None, horizontal_text=False, opening_rim=None, required=False, plain_group=None):
        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name):
            raise OpFailed(f"{ref}: 无法激活孔径标注所属视图 {view}")
        toggle = self._const(["swInputDimValOnCreate"])
        initial_prompt = self.sw.GetUserPreferenceToggle(toggle) if toggle is not None else None
        self.model.ClearSelection2(True)
        try:
            if opening_rim:
                from .hole_note_print import select_exit_rim

                select_exit_rim(self, v, ref, opening_rim)
            elif not self._select_drawing_entity(v.Name, ref, anchor, ("EDGE",), 1, arc=True):
                raise OpFailed(f"{ref}: 无法选择孔的圆边")
            if toggle is not None:
                self.sw.SetUserPreferenceToggle(toggle, False)
            display = self.model.AddDiameterDimension2(position[0] * MM, position[1] * MM, 0)
            if display is None or display.Type2 != self._k("swDiameterDimension", 6):
                raise OpFailed(f"{ref}: 未生成原生直径尺寸")
            diameter_prefix = prefix + "<MOD-DIAM>"
            self._set_dimension_affixes(display, diameter_prefix, suffix)
            horizontal_text = horizontal_text or deviations is not None
            if horizontal_text and display.SetBrokenLeader2(False, self._k("swBrokenLeaderHorizontalText", 2)) != 0:
                raise OpFailed(f"{ref}: 无法设置孔径标注的水平引线文字")
            if deviations is not None:
                lower, upper = deviations
                precision = max(0, *(-Decimal(f"{value:.15g}").as_tuple().exponent for value in deviations))
                keep = self._k("swDoNotChangePrecisionSetting", -1)
                if (precision > 8 or not self._set_bilateral(display, upper, lower, ref)
                        or display.SetPrecision3(keep, keep, precision, keep) != 0):
                    raise OpFailed(f"{ref}: 无法设置原生孔径上下偏差及显示精度")
                get_precision = display.GetPrimaryTolPrecision2
                if (get_precision() if callable(get_precision) else get_precision) != precision:
                    raise OpFailed(f"{ref}: 原生孔径偏差的显示精度与规格不一致")
            if horizontal_text:
                self.model.GraphicsRedraw2()
                self._align_diameter_text(display, position[0] * MM, ref)
            row = self._native_view_dimension(display, v)
            if not row or not row["associative"] or not row["nominal"] or not math.isclose(
                row["value_mm"], diameter, rel_tol=5e-6, abs_tol=0.001
            ):
                raise OpFailed(f"{ref}: 孔径尺寸未关联、使用覆盖值或与计划 {diameter:g} mm 不一致：{row}")
            if row["prefix"].strip() != diameter_prefix or row["suffix"].strip() != suffix.strip():
                raise OpFailed(f"{ref}: 原生孔径标注的孔数、直径符号或通孔说明不完整：{row}")
            if deviations is not None:
                actual = row.get("diameter_tolerance")
                if actual is None or any(not math.isclose(actual[key], expected, rel_tol=1e-9, abs_tol=1e-10)
                                         for key, expected in zip(("lower", "upper"), deviations)):
                    raise OpFailed(f"{ref}: 原生孔径偏差与规格不一致：{row}")
            if plain_group:
                from .plate_pitch import register_plain

                register_plain(self, row, plain_group)
            return row
        finally:
            self.model.ClearSelection2(True)
            if toggle is not None:
                self.sw.SetUserPreferenceToggle(toggle, bool(initial_prompt))

    def _align_diameter_text(self, display, left: float, ref: str) -> None:
        annotation = self._qi(self._qi(display, "DisplayDimension").GetAnnotation(), "Annotation")
        if not callable(getattr(annotation, "GetDisplayData", None)):
            return
        data = self._qi(annotation.GetDisplayData(), "DisplayData")
        count = data.GetTextCount() if data is not None else 0
        if type(count) is not int or count < 1:
            return
        positions = [data.GetTextPositionAtIndex(i)[0] for i in range(count) if data.GetTextAtIndex(i).strip()]
        if not positions or not all(map(math.isfinite, positions)):
            raise OpFailed(f"{ref}: SolidWorks did not return the printed diameter text locations")
        shift = left - min(positions)
        if abs(shift) <= .1 * MM:
            return
        # AddDiameterDimension2 uses the dimension's attachment, while the plan places the text's left edge.
        anchor = annotation.GetPosition
        x, y, z = anchor() if callable(anchor) else anchor
        if not annotation.SetPosition2(x + shift, y, z):
            raise OpFailed(f"{ref}: SolidWorks could not align the diameter text with the planned position")

    # ---- 精度符号（GB/T 1182 / GB/T 131） ----

    def _const(self, names) -> int | None:
        for n in names:
            v = getattr(self.c, n, None)
            if isinstance(v, int):
                return v
        return None

    def op_probe_gdt_constants(self):
        found = {n: getattr(self.c, n) for n in dir(self.c)
                 if n.startswith(("swGcs", "swMc", "swSF", "swLeader", "swDatum")) and isinstance(getattr(self.c, n, None), int)}
        return {"constants": found}

    def _gdt_fallback(self, view, ref, text, at_model, reason):
        self.op_leader_note(view, text, at_model, ref)
        self.readback.setdefault("gdt_fallback", []).append(ref)
        return {"fallback": reason}

    def op_datum_tag(self, view, ref, at, pos, fallback_text, at_model, label, style="template"):
        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name) or pos is None:
            raise OpFailed(f"{ref}: 缺少基准标记的视图或位置")
        self.model.ClearSelection2(True)
        annotation = None
        try:
            if not self._select_drawing_entity(v.Name, ref, at, ("EDGE",), 1):
                raise OpFailed(f"{ref}: 无法选择基准关联的实体边")
            edge = self.model.SelectionManager.GetSelectedObject6(1, -1)
            expected_target = self._annotation_target_id(v, edge) if edge is not None else None
            tag = self._qi(self.model.InsertDatumTag2(), "DatumTag")
            if tag is None:
                raise OpFailed(f"{ref}: InsertDatumTag2 未生成原生基准标记")
            annotation = self._qi(tag.GetAnnotation(), "Annotation")
            if not tag.SetLabel(label) or tag.GetLabel() != label:
                raise OpFailed(f"{ref}: 原生基准标记的字母回读不符")
            if style == "square_filled":
                square = self._k("swDatumDisplayType_Square", 1)
                if not tag.SetDisplayStyle(False, square):
                    raise OpFailed(f"{ref}: 不能设置方框基准")
                tag.FilledTriangle = True
                if tag.GetUseDocDisplayStyle() or tag.GetDisplayStyle() != square or not tag.FilledTriangle:
                    raise OpFailed(f"{ref}: 方框实心三角基准回读不符")
            if not annotation.SetPosition2(pos[0] * MM, pos[1] * MM, 0):
                raise OpFailed(f"{ref}: 无法放置原生基准标记")
            targets = self._native_annotation_targets(annotation)
            if len(targets) != 1:
                raise OpFailed(f"{ref}: 原生基准标记缺少唯一的实体边关联")
            if expected_target is not None:
                target = self._annotation_target_id(v, targets[0])
                if target is None or self._same_annotation_target(expected_target, target) is not True:
                    raise OpFailed(f"{ref}: 原生基准标记未关联到所选实体边")
        except Exception:
            if annotation is not None:
                self.model.ClearSelection2(True)
                if not annotation.Select3(False, None) or not self.model.Extension.DeleteSelection2(0):
                    raise OpFailed(f"{ref}: 无法清除创建失败的原生基准标记")
            raise
        finally:
            self.model.ClearSelection2(True)
        self.readback.setdefault("gdt_native", []).append(ref)
        return {"label": label, "attached": True}

    def op_gtol(self, view, ref, at, pos, fallback_text, at_model, type, diameter, value, datums, leader):  # noqa: A002
        from .gtol import drawing_value, write_frame

        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name) or pos is None:
            raise OpFailed(f"{ref}: 缺少公差框格的视图或位置")
        major = int(str(self.sw.RevisionNumber()).split(".", 1)[0])
        if major == 30:
            return self._gdt_fallback(view, ref, fallback_text, at_model,
                                      "SolidWorks 2022 不提供新格式公差框格的写入接口")
        mm_per_unit = self._drawing_length_to_mm()
        if mm_per_unit is None:
            raise OpFailed(f"{ref}: 无法确定图纸公差使用的长度单位")
        display_value = drawing_value(value, mm_per_unit)
        self.model.ClearSelection2(True)
        annotation = None
        try:
            if leader and not self._select_drawing_entity(v.Name, ref, at, ("EDGE",), 1):
                raise OpFailed(f"{ref}: 无法选择公差引线关联的实体边")
            edge = self.model.SelectionManager.GetSelectedObject6(1, -1) if leader else None
            expected_target = self._annotation_target_id(v, edge) if edge is not None else None
            gtol = self._qi(self.model.InsertGtol(), "Gtol")
            if gtol is None:
                raise OpFailed(f"{ref}: InsertGtol 未生成原生公差符号")
            annotation = self._qi(gtol.GetAnnotation(), "Annotation")
            frame = write_frame(gtol, type, display_value, diameter, datums, modern=major >= 31)
            if not annotation.SetPosition2(pos[0] * MM, pos[1] * MM, 0):
                raise OpFailed(f"{ref}: 无法放置原生公差框格")
            targets = self._native_annotation_targets(annotation)
            attached = bool(targets)
            if annotation.IsDangling() or len(targets) != int(leader):
                raise OpFailed(f"{ref}: 原生公差框格的引线关联与计划不符")
            if expected_target is not None:
                target = self._annotation_target_id(v, targets[0])
                if target is None or self._same_annotation_target(expected_target, target) is not True:
                    raise OpFailed(f"{ref}: 原生公差框格未关联到所选实体边")
        except Exception:
            if annotation is not None:
                self.model.ClearSelection2(True)
                if not annotation.Select3(False, None) or not self.model.Extension.DeleteSelection2(0):
                    raise OpFailed(f"{ref}: 无法清除创建失败的原生公差框格")
            raise
        finally:
            self.model.ClearSelection2(True)
        self.readback.setdefault("gdt_native", []).append(ref)
        return {**frame, "attached": attached}

    def op_surface_finish(self, view, ref, at, pos, fallback_text, at_model, ra, leader, angle=0.0,
                          pocket_floor_point=None, required=False):
        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name) or (pos is None and at is None):
            raise OpFailed(f"{ref}: 缺少表面粗糙度符号的视图或位置")
        sym = self._const(("swSFMachining_Req", "swSFMachiningReq", "swSFMACHINING_REQ"))
        if sym is None:
            if required:
                raise OpFailed(f"{ref}: native machining surface finish symbol is unavailable")
            return self._gdt_fallback(view, ref, fallback_text, at_model, "常量表中没有 swSFMachining_Req")
        if pocket_floor_point is not None:
            from .part_drawing_geometry import project_model_points_mm

            [pick] = project_model_points_mm(self, v, [pocket_floor_point])
            pos = tuple(coordinate + planned - previous for coordinate, planned, previous in zip(pick, pos, at, strict=True))
            at = pick
        loc = pos or at
        self.model.ClearSelection2(True)
        annotation = None
        try:
            expected_target = None
            if at is not None:
                if not self._select_drawing_entity(v.Name, ref, at, ("EDGE",), 1):
                    raise OpFailed(f"{ref}: 无法选择粗糙度关联的实体边")
                edge = self.model.SelectionManager.GetSelectedObject6(1, -1)
                expected_target = self._annotation_target_id(v, edge) if edge is not None else None
            leader_type = self._k("swSTRAIGHT", 1) if leader else self._k("swNO_LEADER", 0)
            sf = self.model.Extension.InsertSurfaceFinishSymbol3(
                sym, leader_type, loc[0] * MM, loc[1] * MM, 0, self._const(("swSFNone_Lay", "swSFLayNone")) or 0,
                self._const(("swFILLED_ARROWHEAD", "swArrowFilled")) or 0, "", "", "", "", f"Ra {ra}", "", "")
            if not sf:
                raise OpFailed(f"{ref}: InsertSurfaceFinishSymbol3 未生成原生符号")
            sf = self._qi(sf, "SFSymbol")
            annotation = self._qi(sf.GetAnnotation(), "Annotation")
            if at is None and not annotation.SetPosition2(loc[0] * MM, loc[1] * MM, 0):
                raise OpFailed(f"{ref}: 无法放置自由粗糙度符号")
            if angle:
                sf.Angle = math.radians(angle)
            content = self._surface_finish_content(sf)
            measured = roughness_um(content["roughness_text"])
            targets = self._native_annotation_targets(annotation)
            if (content["symbol"] != sym or measured is None or not math.isclose(measured, ra, rel_tol=1e-9, abs_tol=1e-9)
                    or annotation.IsDangling() or len(targets) != int(at is not None)):
                raise OpFailed(f"{ref}: 原生粗糙度数值、符号类型或引线与计划不符")
            if expected_target is not None:
                target = self._annotation_target_id(v, targets[0])
                if target is None or self._same_annotation_target(expected_target, target) is not True:
                    raise OpFailed(f"{ref}: 原生粗糙度符号未关联到所选实体边")
            evidence = {"ra_um": measured, "attached": bool(targets)}
            if pocket_floor_point is not None:
                from .pocket_floor_finish import record

                evidence.update(record(self, v, sf, ref, ra, pocket_floor_point))
        except Exception:
            if annotation is not None:
                self.model.ClearSelection2(True)
                if not annotation.Select3(False, None) or not self.model.Extension.DeleteSelection2(0):
                    raise OpFailed(f"{ref}: 无法清除创建失败的原生粗糙度符号")
            raise
        finally:
            self.model.ClearSelection2(True)
        self.readback.setdefault("gdt_native", []).append(ref)
        return evidence

    def op_general_surface_finish(self, ref, at, ra_um, material_removal):
        from .sheet_format import set_font

        self.model.ClearSelection2(True)
        if self.model.ActivateView("") is False:
            raise OpFailed(f"{ref}: could not activate the drawing sheet")
        code = {"unspecified": self._k("swSFBasic", 0),
                "prohibited": self._k("swSFDont_Machine", 2)}[material_removal]
        position = (at[0] * MM, at[1] * MM, 0.)
        maximum = str(ra_um).removesuffix(".0") if ra_um is not None else ""
        mark = self._qi(self.model.Extension.InsertSurfaceFinishSymbol3(
            code, self._k("swNO_LEADER", 0), *position, 0, 0, "", "", "", "", maximum, "", ""), "SFSymbol")
        if mark is None:
            raise OpFailed(f"{ref}: SolidWorks did not create a native surface finish symbol")
        annotation = self._qi(mark.GetAnnotation(), "Annotation")
        try:
            # This field places the general legend to the left of the symbol in the shop convention.
            if not mark.SetText(self._k("swSFSymbolMaterialRemovalAllowance", 1), "其余"):
                raise OpFailed(f"{ref}: could not set the general surface finish legend")
            set_font(self, annotation, 2.55 * MM)
            if not annotation.SetPosition2(*position) or annotation.GetLeaderCount():
                raise OpFailed(f"{ref}: could not place a leaderless sheet surface finish symbol")
            content = self._surface_finish_content(mark, sheet_level=True)
            if (content.get("scope") != "general" or content["symbol"] != code or content["roughness_text"] != maximum
                    or annotation.IsDangling() or annotation.GetAttachedEntities3()):
                raise OpFailed(f"{ref}: the native general surface finish does not match the drawing")
        except Exception as exc:
            self.model.ClearSelection2(True)
            if not annotation.Select3(False, None) or not self.model.Extension.DeleteSelection2(0):
                raise OpFailed(f"{ref}: could not clear the failed surface finish symbol") from exc
            raise
        finally:
            self.model.ClearSelection2(True)
        return content

    def _surface_finish_content(self, symbol, *, sheet_level=False):
        maximum = symbol.GetText(self._k("swSFSymbolMaximumRoughness", 5)) or ""
        primary = symbol.GetText(self._k("swSFSymbolRoughnessValue1", 8)) or ""
        kind = symbol.GetSymbol()
        result = {"symbol": kind, "maximum": maximum, "primary": primary, "roughness_text": maximum or primary}
        if sheet_level and symbol.GetText(self._k("swSFSymbolMaterialRemovalAllowance", 1)) == "其余":
            process = {self._k("swSFBasic", 0): "unspecified", self._k("swSFDont_Machine", 2): "prohibited"}
            result.update(scope="general", material_removal=process.get(kind))
        return result

    def op_hole_tags(self, view: str, tags):
        v = self.views.get(view)
        if v is None or not self.model.ActivateView(v.Name):
            raise OpFailed(f"view {view} not on sheet")
        self.model.ClearSelection2(True)
        n = 0
        for t in tags:
            note = self.model.InsertNote(t["text"])
            if note is None:
                continue
            note.GetAnnotation().SetPosition2(t["at"][0] * MM, t["at"][1] * MM, 0)
            n += 1
        if n < len(tags):
            raise OpFailed(f"孔号注释只插入 {n}/{len(tags)}")
        self.readback["hole_tag_view"] = {"role": view, "name": v.Name}
        return {"tags": n}

    def _set_cell(self, tbl, r: int, c: int, text: str, *, include_hidden=False) -> None:
        """ITableAnnotation.Text(row, col) 是带参数的属性：晚绑定下用 PROPERTYPUT 写入。"""
        prop, indices = ("Text2", (r, c, True)) if include_hidden else ("Text", (r, c))
        try:
            import pythoncom
            ole = tbl._oleobj_
            ole.Invoke(ole.GetIDsOfNames(prop), 0, getattr(pythoncom, "DISPATCH_PROPERTYPUT", 4), 0, *indices, text)
        except ImportError:  # 非 Windows（假对象测试）：只记录调用
            getattr(tbl, prop)(*indices)

    def op_revision_table(self, origin, rows, frame_left_mm):
        from . import revision

        count = revision.write_placed_table(self, origin, rows, frame_left_mm)
        self.readback["revision_rows"] = count
        return {"rows": len(rows), "read": count}

    def op_hole_table(self, box, columns, widths, rows, caption=True):
        x0, y0 = box[0] * MM, box[1] * MM
        tbl = self.model.InsertTableAnnotation2(False, x0, y0, self._k("swBOMConfigurationAnchor_BottomLeft", 3), "",
                                                len(rows) + 1, len(columns))
        if tbl is None:
            raise OpFailed("InsertTableAnnotation2 failed")
        for c, (name, w) in enumerate(zip(columns, widths)):
            self._set_cell(tbl, 0, c, name)
            try:
                tbl.SetColumnWidth(c, w * MM, 0)
            except Exception:  # noqa: BLE001
                pass
        for r, row in enumerate(rows, 1):
            for c, val in enumerate(row):
                self._set_cell(tbl, r, c, str(val))
        got = []
        for r, row in enumerate(rows, 1):
            # Read displayed values, including the machining instructions.
            # Text() can return the source string even for a blank cell.
            cells = [str(tbl.DisplayedText2(r, c, True) or "").strip() for c in range(4)]
            if not cells[3] or cells != [str(value).strip() for value in row]:
                raise OpFailed(f"SolidWorks hole table row {row[0]} displays {cells!r}, expected {row!r}")
            got.append(cells)
        self.readback["hole_table_rows"] = got
        self.readback["hole_table_region"] = {"box": box, "widths": widths}
        if caption:
            note = self.model.InsertNote("孔表")
            if note is not None:
                note.GetAnnotation().SetPosition2(x0, (box[3] + 2) * MM, 0)
        return {"rows": len(rows), "read": len(got)}

    def op_warn(self, message: str):
        """规划层已知的缺项（不影响出图）：记入 readback 供 check_drawing 汇报。"""
        self.readback.setdefault("warnings", []).append(message)
        return {"warning": message}

    def op_table(self, origin, columns, widths, rows, title: str = ""):
        """通用表格（齿轮参数表等）：origin = 左上角（图纸 mm），表头在上；逐格写入并回读。"""
        x0, y0 = origin[0] * MM, origin[1] * MM
        # TODO(实机核对): swBOMConfigurationAnchor_TopLeft 取值（缺省 1）
        tbl = self.model.InsertTableAnnotation2(False, x0, y0, self._k("swBOMConfigurationAnchor_TopLeft", 1), "",
                                                len(rows) + 1, len(columns))
        if tbl is None:
            raise OpFailed("InsertTableAnnotation2 failed")
        for c, (name, w) in enumerate(zip(columns, widths)):
            self._set_cell(tbl, 0, c, name)
            try:
                tbl.SetColumnWidth(c, w * MM, 0)
            except Exception:  # noqa: BLE001
                pass
        for r, row in enumerate(rows, 1):
            for c, val in enumerate(row):
                self._set_cell(tbl, r, c, str(val))
        got = [[str(tbl.Text(r, c)).strip() for c in range(len(columns))] for r in range(1, len(rows) + 1)]
        self.readback.setdefault("tables", []).append({"title": title, "rows": got})
        return {"rows": len(rows)}

    def op_note(self, text: str, anchor: str, at: list[float] | None = None):
        """at：注释左上角（图纸 mm，规划层给出，与 SVG 同位置）；缺省时退回标题栏上方的旧规则。"""
        self.model.ClearSelection2(True)
        self.model.ActivateView("")
        note = self.model.InsertNote(text)
        if note is None:
            raise OpFailed("InsertNote failed")
        annotation = self._qi(note.GetAnnotation(), "Annotation")
        if self.gb_sheet_format:
            from .sheet_format import set_font
            set_font(self, annotation)
        if at is not None:
            annotation.SetPosition2(at[0] / 1000, at[1] / 1000, 0)
        else:
            sh = self.model.GetCurrentSheet()
            size = sh.GetSize(0.0, 0.0)
            w, h = size[1:3] if len(size) > 2 else (0.42, 0.297)
            annotation.SetPosition2(w - 0.185, 0.07 + 0.005 * text.count("\n"), 0)
        self.readback.setdefault("notes", []).append("notes")
        return {}

    # swconst 中名称以实机为准；取不到时用 API 帮助里的枚举值
    def _k(self, name: str, default: int) -> int:
        try:
            return getattr(self.c, name)
        except AttributeError:
            return default

    def _qi(self, obj, iface: str):
        """Resolve a specific interface for a COM object, including untyped API return values."""
        if obj is None:
            return None
        name = iface if iface.startswith("I") else f"I{iface}"
        binder = getattr(type(self.sw), "bind_interface", None)
        if binder is not None and hasattr(obj, "_oleobj_"):
            try:
                return binder(self.sw, name, obj)
            except KeyError:
                pass
        try:
            import win32com.client as wc
        except ImportError:
            return obj
        names = (iface,) if iface.startswith("I") else (iface, f"I{iface}")
        for name in names:
            try:
                return wc.CastTo(obj, name)
            except Exception:  # noqa: BLE001 — 不同版本的类型库可能只登记其中一个名称
                continue
        # Some SolidWorks objects do not expose the type information that CastTo requires.
        dynamic_dispatch = getattr(getattr(wc, "dynamic", None), "CDispatch", ())
        if isinstance(obj, dynamic_dispatch):
            try:
                return self.sw.bind_interface(names[-1], obj)
            except (AttributeError, KeyError):
                pass
        return obj

    def _comp_keys(self, comp) -> set[str]:
        out = set()
        try:
            path = comp.GetPathName
            out.add(Path(str(path() if callable(path) else path)).stem.lower())
        except Exception:  # noqa: BLE001
            pass
        try:
            out.add(str(comp.GetModelDoc2().GetCustomInfoValue("", "PartNo")).lower())
        except Exception:  # noqa: BLE001
            pass
        return {k for k in out if k}

    def op_bom_table(self, view: str, anchor: str, columns, rows=None, header_bottom: bool = True, bottom_right=None,
                     scope: str = "top_level"):
        v = self.views[view]
        self.model.ActivateView(v.Name)
        tpl = self.templates.get("bom", "")
        cfg = str(v.ReferencedConfiguration or "")
        bom_type = {"top_level": self.c.swBomType_TopLevelOnly, "parts_only": self._k("swBomType_PartsOnly", 1)}[scope]
        x, y = bottom_right or (400., 100.)
        if self.gb_sheet_format:
            x -= 5  # The supplied GB frame has a 10 mm right margin.
        bom = v.InsertBomTable4(bottom_right is None, x*MM, y*MM, self.c.swBOMConfigurationAnchor_BottomRight,
                                bom_type, cfg, tpl, False, self.c.swNumberingType_Detailed, False)
        if bom is None:
            raise OpFailed("InsertBomTable4 failed")
        if not rows:
            return {}
        tbl = self._qi(bom, "ITableAnnotation")
        bom = self._qi(bom, "IBomTableAnnotation")
        notes = []
        if header_bottom:  # GB/T 10609.2：表头在下，序号自下而上
            try:
                tbl.SetHeader(self._k("swTableHeader_Bottom", 2), 1)
            except Exception as e:  # noqa: BLE001
                notes.append(f"SetHeader: {e}")
        for i in range(int(tbl.ColumnCount), len(columns)):
            if not tbl.InsertColumn2(self._k("swTableItemInsertPosition_Last", 4), 0, columns[i][0], 0):
                raise OpFailed(f"Could not add BOM column {columns[i][0]}")
        column_types = {"序号": self._k("swBomTableColumnType_ItemNumber", 202),
                        "数量": self._k("swBomTableColumnType_Quantity", 203)}
        widths = {"序号": 12, "代号": 42, "名称": 48, "数量": 14, "材料": 40, "备注": 24}
        for i, (title, prop) in enumerate(columns):
            if prop:
                tbl.SetColumnType3(i, self._k("swBomTableColumnType_CustomProperty", 204), True, prop)
            elif title in column_types and tbl.GetColumnType(i) != column_types[title]:
                tbl.SetColumnType3(i, column_types[title], True, None)
            tbl.SetColumnTitle2(i, title, True)
            if bottom_right and title in widths:
                tbl.SetColumnWidth(i, widths[title]*MM, 0)
        want = {r["item"]: r for r in rows}

        def data_rows():
            n = int(tbl.RowCount or 0)
            return list(range(0, n - 1)) if header_bottom else list(range(1, n))

        def item_of(row) -> int | None:
            comps = bom.GetComponents2(row, cfg) or []
            keys = self._comp_keys(self._qi(comps[0], "Component2")) if comps else set()
            return next((it for it, r in want.items() if keys & set(r["keys"])), None)

        # MoveRow only accepts adjacent indices. Number the rows in the planned order.
        target = sorted(want, reverse=header_bottom)
        actual = [item_of(row) for row in data_rows()]
        first_row = 0 if header_bottom else 1
        before = self._k("swTableItemInsertPosition_Before", 2)
        for pos, it in enumerate(target):
            if it not in actual[pos:]:
                continue
            cur = actual.index(it, pos)
            for index in range(cur, pos, -1):
                if not tbl.MoveRow(first_row + index, before, first_row + index - 1):
                    notes.append(f"MoveRow: could not move item {it} up from row {first_row + index}")
                    break
                actual[index - 1], actual[index] = actual[index], actual[index - 1]
        # 回读：序号 / 代号 / 数量（列号按 columns 顺序）
        ci = {t: i for i, (t, _) in enumerate(columns)}
        if any("pinned_source" in row for row in rows):
            from .trial_bom import bind_table

            self.readback["trial_bom_binding"] = bind_table(self, tbl, bom, cfg, rows, ci)
        for r in data_rows():
            w = want.get(item_of(r))
            if w and w.get("remark"):
                tbl.SetText(r, ci["备注"], w["remark"])
        for r in data_rows():  # 标准件：代号/名称/材料栏写规划显示值（标准号、名称规格、性能等级）
            it = item_of(r)
            w = want.get(it) if it is not None else None
            if not w or not w.get("override"):
                continue
            for col, key in (("代号", "part_no"), ("名称", "title"), ("材料", "material")):
                if col not in ci:
                    continue
                try:  # TODO(实机核对)：ITableAnnotation.Text 为带参属性，pywin32 动态绑定下的写法
                    tbl.SetText(r, ci[col], str(w[key]))
                except Exception:  # noqa: BLE001
                    try:
                        tbl.Text[r, ci[col]] = str(w[key])
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"override row {r} {col}: {e}")
        if self.gb_sheet_format:
            for row in range(int(tbl.RowCount)):
                for col in range(len(columns)):
                    fmt = self._qi(tbl.GetCellTextFormat(row, col), "TextFormat")
                    fmt.TypeFaceName = "宋体"
                    tbl.SetCellTextFormat(row, col, False, fmt)
        got = []
        for r in data_rows():
            got.append([str(tbl.DisplayedText2(r, ci[key], True)).strip() for key in ("序号", "代号", "数量")])
        self.readback["bom_rows"] = got
        from .table_layout import fit_bom_to_sheet_frame

        placement = fit_bom_to_sheet_frame(self, tbl) if bottom_right else None
        return {"rows": len(got), **({"notes": notes} if notes else {}), **({"placement": placement} if placement else {})}

    @staticmethod
    def _matches_assembly_data(data, target):
        return (len(data) >= 13 and math.dist(data[:9], target[:9]) <= 1e-5
                and math.dist(data[9:12], target[9:12]) <= 0.01 * MM
                and math.isclose(data[12], target[12], rel_tol=0, abs_tol=1e-6))

    @staticmethod
    def _matches_assembly_transform(component, target):
        try:
            return SwExecutor._matches_assembly_data(component.Transform2.ArrayData, target)
        except Exception:  # noqa: BLE001
            return False

    def _placed_as_planned(self, component, row):
        return any(self._matches_assembly_transform(component, _assembly_transform_data(row[field]))
                   for field in ("transform", "mated_placeholder") if field in row)

    def _balloon_entity_matches(self, entity, component_name):
        try:
            owner = self._qi(entity, "Entity").GetComponent()
            path = str(owner.Name2)
            return path == component_name or path.startswith(component_name + "/")
        except Exception:  # noqa: BLE001
            return False

    def _select_balloon_target(self, view, drawing_component, anchor):
        name = str(drawing_component.Component.Name2)
        for kind in ("FACE", "EDGE"):
            self.model.ClearSelection2(True)
            selected = self.model.Extension.SelectByID2("", kind, anchor[0], anchor[1], 0, False, 0, None, 0)
            if selected and self._balloon_entity_matches(self.model.SelectionManager.GetSelectedObject6(1, -1), name):
                return True
        self.model.ClearSelection2(True)
        from .assembly_drawing import select_balloon_edge

        return select_balloon_edge(self, view, drawing_component.Component, anchor)

    def op_bom_balloons(self, view: str, balloons, frame_left_mm: float = 5.0, dimension_zones=()):
        """Attach each item to the planned occurrence and check the actual leader owner."""
        from .assembly_drawing import place_balloon_in_visible_view, visible_balloon_components

        v = self.views[view]
        views = list(self.views.values())
        children = [self._qi(dc, "DrawingComponent") for dc in v.RootDrawingComponent.GetChildren() or ()]
        components = [(dc, self._comp_keys(dc.Component)) for dc in children]
        options = self.model.Extension.CreateBalloonOptions()
        options.Style = self._k("swBS_Circular", 1)
        options.Size = self._k("swBF_Tightest", 0)
        options.UpperTextContent = self._k("swBalloonTextItemNumber", 1)
        placed, missing, alternate = [], [], []
        clearance = {"dimension_zones": dimension_zones} if dimension_zones else {}
        for b in balloons:
            keys = set(b["keys"])
            matches = [dc for dc, candidates in components if keys & candidates]
            if b.get("transform") is not None:
                matches = [dc for dc in matches if self._placed_as_planned(dc.Component, b)]
            if len(matches) != 1:
                missing.append(b["instance"])
                continue
            self.model.ActivateView(v.Name)
            drawing_component = matches[0]
            component = str(drawing_component.Component.Name2)
            if child := b.get("child_path"):
                target_path = component + "/" + child
                found = place_balloon_in_visible_view(
                    self, [v, *(candidate for candidate in views if candidate is not v)],
                    target_path, b["item"], b["pos"], frame_left_mm, exact=True, identity=b.get("child_identity"), **clearance,
                )
                if not found or found["instance"] != target_path:
                    raise OpFailed(f"No verified visible edge and space for BOM item {b['item']} on {target_path}")
                self.readback.setdefault("balloon_children", {})[str(b["item"])] = target_path
                placed.append(b["item"])
                alternate.append(found)
                continue
            if not self._select_balloon_target(v, drawing_component, b["anchor"]):
                found = place_balloon_in_visible_view(
                    self, [v, *(candidate for candidate in views if candidate is not v)],
                    component, b["item"], b["pos"], frame_left_mm, **clearance,
                )
                if found:
                    placed.append(b["item"])
                    alternate.append(found)
                    continue
                if (not any(visible_balloon_components(self, v, component))
                        or not drawing_component.Select(False, None)):
                    missing.append(b["instance"])
                    continue
            note = self._qi(self.model.Extension.InsertBOMBalloon2(options), "Note")
            if note is None:
                missing.append(b["instance"])
                continue
            annotation = self._qi(note.GetAnnotation(), "Annotation")
            if (annotation.IsDangling() or not any(self._balloon_entity_matches(entity, component)
                                                   for entity in self._native_annotation_targets(annotation))):
                raise OpFailed(f"BOM balloon {b['item']} is not attached to {b['instance']} ({component})")
            if not annotation.SetPosition2(b["pos"][0], b["pos"][1], 0):
                raise OpFailed(f"BOM balloon {b['item']} could not be positioned")
            placed.append(b["item"])
        self.model.ClearSelection2(True)
        self.readback["balloon_items"] = [item for candidate in views for item in self._read_balloons(candidate)]
        if missing:
            raise OpFailed(f"Cannot create BOM balloons for these planned occurrences: {', '.join(missing)}")
        return {"placed": placed, **({"alternate": alternate} if alternate else {})}

    def op_projection_note(self, text, near, frame_left):
        """标题栏模板不一定有投影栏：在标题栏附近的空位写明第几角画法。"""
        from . import table_layout
        from .sheet_format import set_font

        try:
            sheet, *_ = self._qi(self.model, "DrawingDoc").GetViews()
            space = table_layout.read(self, sheet, frame_left=frame_left * MM, include_frame=True)
            x0, _, _, y1 = space.place([v * MM for v in near], 34 * MM, 6 * MM, label="projection note")
        except (OpFailed, ValueError, TypeError) as exc:  # 量不出或没有空位：不写，不算出图问题
            return {"skipped": str(exc)}
        self.model.ClearSelection2(True)
        note = self._qi(self.model.InsertNote(text), "Note")
        if note is None:
            raise OpFailed("could not insert the projection note")
        annotation = self._qi(note.GetAnnotation(), "Annotation")
        if not annotation.SetPosition2(x0 + 1 * MM, y1 - 1 * MM, 0.):
            raise OpFailed("could not position the projection note")
        set_font(self, annotation, 2.55 * MM)
        return {}

    def op_component_notes(self, notes):
        """引线说明：挂在规划的那一件上，核对引线所属组件。"""
        missing = []
        for n in notes:
            v = self.views[n["view"]]
            found = [dc for dc in (self._qi(c, "DrawingComponent") for c in v.RootDrawingComponent.GetChildren() or ())
                     if set(n["keys"]) & self._comp_keys(dc.Component) and self._placed_as_planned(dc.Component, n)]
            self.model.ActivateView(v.Name)
            if len(found) != 1 or not self._select_balloon_target(v, found[0], n["anchor"]):
                missing.append(n["instance"])
                continue
            note = self._qi(self.model.InsertNote(n["text"].replace("\n", "\r")), "Note")
            if note is None:
                missing.append(n["instance"])
                continue
            annotation = self._qi(note.GetAnnotation(), "Annotation")
            name = str(found[0].Component.Name2)
            if (annotation.IsDangling() or not any(self._balloon_entity_matches(entity, name)
                                                   for entity in self._native_annotation_targets(annotation))):
                raise OpFailed(f"{n['ref']}: note is not attached to {n['instance']} ({name})")
            style = self._k("swBENT_LEADER", 3)
            if (annotation.SetLeader3(style, annotation.GetLeaderSide(), True, False, False, False) < 0
                    or not annotation.SetPosition2(*n["pos"], 0.)):
                raise OpFailed(f"{n['ref']}: could not position the note")
        self.model.ClearSelection2(True)
        if missing:
            raise OpFailed(f"引线说明指不到这些件（在该视图里看不见）：{'、'.join(missing)}。改 balloon_view 或去掉这条 place_notes")

    def _read_balloons(self, v) -> list[str]:
        items = []
        try:
            n = self._qi(v.GetFirstNote(), "Note")
            for _ in range(5000):  # 上限：防止异常的注释链死循环
                if n is None:
                    break
                if n.IsBomBalloon() is True and self._native_annotation_visible(n.GetAnnotation()):
                    items.append(str(n.GetText()).strip())
                n = self._qi(n.GetNext(), "Note")
        except Exception:  # noqa: BLE001
            pass
        return items

    def op_auto_balloon(self, view: str):
        v = self.views[view]
        self.model.ClearSelection2(True)
        self.model.Extension.SelectByID2(v.Name, "DRAWINGVIEW", 0, 0, 0, False, 0, None, 0)
        opts = self.model.CreateAutoBalloonOptions()
        self.model.AutoBalloon5(opts)
        return {}

    def op_readback_annotations(self):
        dims = 0
        v = self.model.GetFirstView()
        while v is not None:
            dd = v.GetDisplayDimensions() or []
            dims += len(dd)
            v = v.GetNextView()
        self.readback["dim_count"] = dims
        return {"dim_count": dims}

    # ---------- 修改现有文档 ----------
    def op_open_document(self, path: str, readonly: bool = False, resolve_lightweight: bool = False,
                         configuration: str = ""):
        ext = Path(path).suffix.upper()
        dt = {".SLDPRT": self.c.swDocPART, ".SLDASM": self.c.swDocASSEMBLY, ".SLDDRW": self.c.swDocDRAWING}[ext]
        options = self.c.swOpenDocOptions_Silent | (self.c.swOpenDocOptions_ReadOnly if readonly else 0)
        if resolve_lightweight and ext == ".SLDASM":
            options |= self.c.swOpenDocOptions_OverrideDefaultLoadLightweight
        doc = self.sw.OpenDoc6(path, dt, options, configuration, 0, 0)
        if isinstance(doc, tuple):  # makepy can return the document and the two output status values.
            doc = doc[0]
        if doc is None:
            raise OpFailed(f"OpenDoc6 failed for {path}")
        opened = doc.GetPathName()
        if not opened or Path(opened).resolve() != Path(path).resolve():
            raise OpFailed(f"SolidWorks opened a different document for {path}: {opened!r}")
        self.model = doc
        self.saved_path = Path(path)
        return {"title": doc.GetTitle()}

    def read_native_document(self, *, include_dimension_targets=False, include_note_identity=False, assembly_references=None) -> dict:
        ext = self.saved_path.suffix.upper()
        kind = {".SLDPRT": "part", ".SLDASM": "assembly", ".SLDDRW": "drawing"}[ext]
        result = {"kind": kind, "name": self.model.GetTitle(), "file": str(self.saved_path.resolve()), "source": "cad"}
        if kind == "part":
            mass_properties = self.model.Extension.CreateMassProperty()
            # SolidWorks can initialize the mass calculation with unit density
            # if Volume or the geometry queries run before the first Mass read.
            mass = getattr(mass_properties, "Mass", None)
            volume_m3 = float(mass_properties.Volume)
            volume = volume_m3 / MM ** 3
            if not math.isfinite(volume) or volume < 0:
                raise OpFailed(f"invalid solid volume: {volume}")
            if isinstance(mass, (int, float)) and math.isfinite(mass) and mass >= 0:
                result["mass_kg"] = mass
                if volume_m3 > 0:
                    result["density_kg_m3"] = mass / volume_m3
            if callable(get_material := getattr(self.model, "GetMaterialPropertyName2", None)):
                material = get_material("", "")
                if material and material[0]:
                    result["material"] = material[0]
        if kind != "drawing":
            box = self._qi(self.model, "PartDoc").GetPartBox(True) if kind == "part" else self._qi(self.model, "AssemblyDoc").GetBox(0)
            if not box or len(box) != 6:
                raise OpFailed("solid has no native bounding box")
            size = [(box[i + 3] - box[i]) / MM for i in range(3)]
            if not all(math.isfinite(v) and v >= 0 for v in size):
                raise OpFailed(f"invalid native bounding box: {box}")
            result["bbox_mm"] = size
        if kind == "part":
            names = []
            feature = self.model.FirstFeature()
            while feature is not None:
                names.append(feature.Name)
                feature = feature.GetNextFeature()
            from .plate import read as read_plate

            plate = read_plate(self, box=box, volume=volume)
            return {**result, "feature_names": names, "volume_mm3": volume, **self.op_verify_shaft(), **(plate or {})}

        sheets = None
        if kind == "drawing":
            sheets = self._qi(self.model, "DrawingDoc").GetViews() or []
            from .face_notes import read as read_face_notes
            from .hole_callout import read as read_hole_callouts
            from .part_drawing_geometry import flat_bend_dimension_references
            from .plate_drawing import read_recipe, verify as verify_plate_drawing
            from .plate_hole_table import actual_box as hole_table_box, verify as verify_hole_table
            from .shaft_drawing import read as read_shaft_drawing
            from .slot_grid import read as read_slot_grid

            shaft = read_shaft_drawing(self, sheets=sheets, include_targets=include_dimension_targets)
            dimensions, notes, angles = [], [], []
            flat_patterns, flat_bend_dimensions = [], []
            broken_views = []
            callouts = []
            for number, sheet in enumerate(sheets, 1):
                sheet_name = getattr(sheet[0], "Name", "") if include_note_identity and sheet else ""
                for index, view in enumerate(sheet):
                    displays = view.GetDisplayDimensions() or ()
                    callouts.extend(read_hole_callouts(self, view, number, displays))
                    if shaft is None:
                        dimensions.extend(self._native_view_dimensions(view, include_targets=include_dimension_targets,
                                                                       displays=displays))
                        angles.extend(row for raw in displays
                                      if (row := self._native_angular_dimension(self._qi(raw, "DisplayDimension"), view)))
                    if include_note_identity:
                        sheet_notes = self._native_view_notes(view, identity_sheet=number)
                        notes.extend({**note, "sheet_name": sheet_name} if sheet_name else note for note in sheet_notes)
                    else:
                        notes.extend(self._native_view_notes(view))
                    is_flat = getattr(view, "IsFlatPatternView", None)
                    if index and callable(is_flat) and is_flat() is True:
                        count = int(view.GetBendLineCount())
                        flat_patterns.append({"name": view.Name, "scale": float(view.ScaleDecimal), "bend_lines": count})
                        if count:
                            flat_bend_dimensions.extend(flat_bend_dimension_references(self, view))
                    is_broken = getattr(view, "IsBroken", None)
                    if index and callable(is_broken) and is_broken() is True:
                        active_view = self._qi(view, "View")
                        breaks = [self._qi(line, "BreakLine") for line in active_view.GetBreakLines() or ()]
                        broken_views.append({"name": view.Name, "page": number, "scale": float(view.ScaleDecimal),
                                             "gap_mm": active_view.BreakLineGap / MM,
                                             "breaks": [{"orientation": line.Orientation, "style": line.Style,
                                                         "positions_mm": [line.GetPosition(i) / MM for i in (0, 1)]}
                                                        for line in breaks]})
            result["view_count"] = sum(max(len(sheet) - 1, 0) for sheet in sheets)
            result.update(dimensions=dimensions, note_texts=[note["text"] for note in notes], note_details=notes)
            if callouts:
                result["hole_callouts"] = callouts
            if angles:
                result["angular_dimensions"] = angles
            if broken_views:
                result["broken_views"] = broken_views
            properties = self.model.Extension.CustomPropertyManager("")
            property_names = properties.GetNames() or ()
            if TUBE_ROWS in property_names:
                from .tube_drawing import verify_saved as verify_tube_rows

                verify_tube_rows(self, sheets=sheets)
            if ASSEMBLY_FRAME_LEFT in property_names:
                left = float(properties.Get6(ASSEMBLY_FRAME_LEFT, False)[2])
                if not math.isfinite(left) or left < 5:
                    raise OpFailed("SolidWorks drawing has an invalid saved frame inset")
                result["assembly_frame_left_mm"] = left
            if TRAY_PITCH_DIMENSION in property_names:
                self._verify_formed_hole_pitch(properties.Get6(TRAY_PITCH_DIMENSION, False)[2], sheets, dimensions,
                                               drawing=self._qi(self.model, "DrawingDoc"))
            if OVERALL_BINDINGS in property_names:
                result["overall_dimension_bindings"] = json.loads(properties.Get6(OVERALL_BINDINGS, False)[2])
            if SHEET_METAL_DIMENSION_BINDINGS in property_names:
                result["sheet_metal_dimension_bindings"] = json.loads(properties.Get6(SHEET_METAL_DIMENSION_BINDINGS, False)[2])
            if OVERALL_BINDINGS in property_names or SHEET_METAL_DIMENSION_BINDINGS in property_names:
                for row in dimensions:
                    row["native_id"] = drawing_dimension_id(row.get("name"))
            result.update(self.op_count_dangling(include_details=True, sheets=sheets))
            recipe = read_recipe(self)
            if recipe and (table := recipe.get("hole_table")):
                if len(sheets) != 1:
                    raise OpFailed("SolidWorks plate hole table requires a single drawing sheet")
                result["hole_table_rows"] = verify_hole_table(self, sheets[0], table)
                result["hole_table_box"] = hole_table_box(self, sheets[0], table)
                result["hole_table_bindings"] = [{key: row[key] for key in ("tag", "group", "index")} for row in table["rows"]]
                result["plate_drawing_views"] = [role for role, _ in recipe["views"]]
            if recipe and "pitches" in recipe:
                verify_plate_drawing(self, recipe)
                result["hole_row_pitches"] = [{"ref": ref, **evidence} for ref, evidence in recipe["pitches"].items()]
            if flat_patterns:
                result["flat_pattern_views"] = flat_patterns
                result["flat_bend_dimensions"] = flat_bend_dimensions
            if face_notes := read_face_notes(self, sheets):
                result["face_notes"] = face_notes
            if slot_grid := read_slot_grid(self, sheets):
                result["slot_grid"] = slot_grid
            from .section_floor_dimension import read as read_section_floor_dimensions
            from .shaft_diameter_tolerance import read as read_shaft_diameter_tolerances
            from .pocket_floor_finish import read as read_pocket_floor_finishes
            from .part_drawing_geometry import read_shaft_bore_depths
            from .title_metadata import read as read_title_metadata
            from .title_treatment import read as read_title_treatment

            if title_cells := read_title_treatment(self, sheets=sheets):
                result["title_treatment_cells"] = title_cells
            if metadata_cells := read_title_metadata(self, sheets=sheets):
                result["title_metadata_cells"] = metadata_cells
            if floors := read_section_floor_dimensions(self, sheets=sheets):
                result["section_floor_dimensions"] = floors
            if grooves := read_section_floor_dimensions(self, sheets=sheets, grooves=True):
                result["groove_width_dimensions"] = grooves
            if spans := read_section_floor_dimensions(self, sheets=sheets, projected=True):
                result["edge_distances"] = spans
            if shaft_diameters := read_shaft_diameter_tolerances(self, sheets=sheets):
                result["shaft_diameter_tolerances"] = shaft_diameters
            if bore_depths := read_shaft_bore_depths(self, sheets=sheets):
                result["shaft_bore_depths"] = bore_depths
            if floor_finishes := read_pocket_floor_finishes(self, sheets=sheets):
                result["pocket_floor_finishes"] = floor_finishes
            result.update(shaft or {})
        if kind == "assembly" and assembly_references is not None:
            files, unresolved = assembly_references
            result["reference_scope"] = "active_occurrences"
        else:
            files, unresolved = self.native_references(sheets=sheets)
        if sheets and any(path.suffix.casefold() == ".sldasm" for path in files):
            from .plate_drawing import assembly_bom

            layouts = []
            result["native_bom"] = assembly_bom(self, sheets, table_layouts=layouts)
            if layouts:
                result["native_bom_table_layouts"] = layouts
        return {**result, "references": list(map(str, files)), "unresolved_references": unresolved}

    def resolve_lightweight_assembly(self):
        """Resolve in the owning document. Callers must still verify each loaded model."""
        active = self.sw.ActivateDoc3(self.model.GetTitle(), False, self.c.swDontRebuildActiveDoc, 0)
        if isinstance(active, tuple):
            active = active[0]
        if active is None or Path(active.GetPathName()).resolve() != self.saved_path.resolve():
            raise OpFailed(f"could not activate {self.saved_path} to resolve lightweight components")
        assembly = self._qi(active, "AssemblyDoc")
        status = assembly.ResolveAllLightWeightComponents(False)
        if status == self._k("swResolveNotPerformed", 2) and self.isolated_readonly_assembly:
            # A hidden worker may return swResolveNotPerformed even after
            # activation. Resolve parents first and refresh stale children.
            if self._resolve_lightweight_levels(assembly):
                status = self._k("swResolveOk", 0)
        return assembly, status

    def _resolve_lightweight_levels(self, assembly):
        lightweight = (self._k("swComponentLightweight", 1), self._k("swComponentFullyLightweight", 4))
        resolved = self._k("swComponentFullyResolved", 2)
        changed = self._k("swSuppressionChangeOk", 2)
        previous_depth = -1
        while assembly.GetLightWeightComponentCount():
            candidates = []
            for raw in assembly.GetComponents(False) or ():
                component = self._qi(raw, "Component2")
                if component.GetSuppression2() in lightweight:
                    candidates.append((component.Name2.count("/"), component))
            if not candidates:
                return False
            depth = min(level for level, _ in candidates)
            if depth <= previous_depth:
                return False
            previous_depth = depth
            for level, component in candidates:
                # Resolving one occurrence can already resolve its siblings.
                if level == depth and component.GetSuppression2() in lightweight:
                    if component.SetSuppression2(resolved) != changed:
                        return False
        return True

    def native_references(self, *, active_only=False, sheets=None, top_level_only=True) -> tuple[list[Path], list[str]]:
        models = []
        ext = self.saved_path.suffix.upper()
        if ext == ".SLDASM":
            assembly = self._qi(self.model, "AssemblyDoc")
            if active_only and assembly.GetLightWeightComponentCount():
                assembly, _ = self.resolve_lightweight_assembly()
            components = assembly.GetComponents(top_level_only) or []
            for component in components:
                state = component.GetSuppression2()
                if type(state) is not int:
                    models.append((component.Name2, None))
                elif state == self._k("swComponentSuppressed", 0):
                    if not active_only:
                        # A suppressed occurrence has a saved path and no loaded ModelDoc2.
                        models.append((component.Name2, component.GetPathName))
                elif state not in (1, 2, 3, 4):
                    # An internal ID mismatch (5) cannot confirm a loaded reference.
                    models.append((component.Name2, None))
                else:
                    models.append((component.Name2, getattr(component.GetModelDoc2(), "GetPathName", None)))
        elif ext == ".SLDDRW":
            if sheets is None:
                sheets = self._qi(self.model, "DrawingDoc").GetViews() or []
            for sheet in sheets:
                for view in sheet[1:]:  # the first item represents the sheet
                    base = view
                    model = base.ReferencedDocument
                    while model is None and (base := base.GetBaseView()) is not None:
                        model = base.ReferencedDocument
                    models.append((view.Name, getattr(model, "GetPathName", None)))
        files, unresolved = {}, []
        for label, get_path in models:
            filename = get_path() if callable(get_path) else get_path
            if filename not in files:
                path = Path(filename) if filename else None
                files[filename] = path.resolve() if path is not None and path.is_absolute() and path.is_file() else None
            if files[filename] is None:
                unresolved.append(label)
        return list(dict.fromkeys(path for path in files.values() if path is not None)), unresolved

    def drawing_assembly_references(self, saved):
        """Read actual references in all of the assembly configurations used by a drawing."""
        from ..base import DrawingReferenceReadback

        drawing = self.saved_path
        sheets = self._qi(self.model, "DrawingDoc").GetViews() or ()
        direct, unresolved = self.native_references(sheets=sheets)
        if unresolved or set(direct) != saved[drawing]:
            raise OpFailed(f"unverified drawing references for {drawing.name}: {unresolved}")
        loaded = {drawing: set(direct)}
        suppressed = {}
        visited = set()
        pending = []
        for sheet in sheets:
            for view in sheet[1:]:
                base = view
                model = base.ReferencedDocument
                while model is None and (base := base.GetBaseView()) is not None:
                    model = base.ReferencedDocument
                model = self._qi(model, "ModelDoc2")
                path = Path(model.GetPathName()).resolve()
                if path.suffix.casefold() != ".sldasm":
                    continue
                name = view.ReferencedConfiguration or base.ReferencedConfiguration
                if (path, name) in visited:
                    continue
                cfg = self._qi(model.GetConfigurationByName(name), "Configuration") if name else None
                root = self._qi(cfg.GetRootComponent3(True), "Component2") if cfg is not None else None
                if root is None:
                    raise OpFailed(f"unresolved configuration {name!r} in {path.name}")
                visited.add((path, name))
                pending.append((path, root.GetChildren() or ()))

        while pending:
            owner, components = pending.pop()
            active = loaded.setdefault(owner, set())
            omitted = suppressed.setdefault(owner, set())
            expected = saved.get(owner, set())
            for item in components:
                comp = self._qi(item, "Component2")
                inactive = comp.GetSuppression2() == self._k("swComponentSuppressed", 0)
                document = self._qi(comp.GetModelDoc2(), "ModelDoc2") if not inactive else None
                filename = comp.GetPathName() if inactive else document.GetPathName() if document is not None else ""
                path = Path(filename)
                if not path.is_absolute() or path.resolve() not in expected:
                    raise OpFailed(f"unverified component {comp.Name2} in {owner.name}: {filename}")
                path = path.resolve()
                if inactive:
                    omitted.add(path)
                else:
                    active.add(path)
                    if path.suffix.casefold() == ".sldasm":
                        pending.append((path, comp.GetChildren() or ()))
        # A file used by any active occurrence remains part of the printed graph.
        exclusions = {owner: paths - loaded[owner] for owner, paths in suppressed.items() if paths - loaded[owner]}
        return DrawingReferenceReadback({owner: paths for owner, paths in loaded.items() if owner in saved}, exclusions)

    def drawing_bom_table_layouts(self):
        from .table_layout import bom_table_layout, bom_tables

        sheets = drawing_sheets_in_order(self._qi(self.model, "DrawingDoc"))
        return tuple(layout for page, (_, sheet) in enumerate(sheets, 1) for view, table in bom_tables(self, sheet)
                     if (layout := bom_table_layout(self, table, page, view)) is not None)

    def drawing_bom_print_geometry(self):
        from .bom_balloon_repair import locations

        drawing = self._qi(self.model, "DrawingDoc")
        return self.drawing_bom_table_layouts(), tuple(locations(self, drawing, circular_only=True))

    def drawing_isometric_views(self):
        from .part_drawing_geometry import part_isometric_samples

        drawing = self._qi(self.model, "DrawingDoc")
        if not callable(getattr(drawing, "GetViews", None)) or not callable(getattr(drawing, "GetSheetNames", None)):
            return ()
        sheets = drawing_sheets_in_order(drawing)
        if len(sheets) != 1:
            return ()
        isometric = {"*isometric", SW_ZH_CN_VIEWS["*Isometric"].casefold()}
        views = []
        for view in sheets[0][1][1:]:
            orientation = getattr(view, "GetOrientationName", None)
            if not callable(orientation):
                continue
            iso = str(orientation()).casefold() in isometric
            role = "iso" if iso else standard_view_role(view) if hasattr(view, "Angle") else None
            if role in ("left", "right"):
                doc = getattr(view, "ReferencedDocument", None)
                if not doc or doc.GetType() != self.c.swDocASSEMBLY:
                    continue
            if role in ("iso", "left", "right"):
                samples = part_isometric_samples(self, view)
                views.append({"name": str(view.Name), "scale": view.ScaleDecimal,
                              **({"role": role} if not iso else {}),
                              "position_mm": [value / MM for value in view.Position[:2]],
                              "bounds_mm": [value / MM for value in view.GetOutline()],
                              **({"native_outline_samples_mm": samples} if samples else {})})
        return tuple(views)

    def _note_print_region(self, note, name, text):
        block = {"name": name, "text": text}
        try:
            extent = note.GetExtent() or ()
            points = [float(extent[i]) / MM for i in (0, 1, 3, 4)] if len(extent) == 6 else ()
            if not points or not all(map(math.isfinite, points)) or not (points[0] < points[2] and points[1] < points[3]):
                raise ValueError("native note returned an empty bounding box")
            block["bounds_mm"] = points
        except (AttributeError, ValueError, TypeError, getattr(self.pythoncom, "com_error", OSError)) as exc:
            block["measurement_error"] = str(exc)
        return block

    def drawing_technical_notes(self):
        from .face_notes import print_regions

        drawing = self._qi(self.model, "DrawingDoc")
        groups = getattr(self, "_print_groups", None)
        if groups is None:
            get_views = getattr(drawing, "GetViews", None)
            groups = (get_views() or ()) if callable(get_views) else ()
        blocks_by_sheet = {}
        for views in groups:
            if not views:
                continue
            for note in view_notes(self, views[0]):
                value = str(note.GetText() or "").strip()
                if not value or value.splitlines()[0].strip().rstrip(":：").rstrip() != "技术要求":
                    continue
                annotation = note.GetAnnotation()
                if not self._native_annotation_visible(annotation):
                    continue
                layer = annotation.Layer
                if layer and not self.model.GetLayerManager().GetLayer(layer).Printable:
                    continue
                name = getattr(annotation, "GetName", None)
                name = (name() if callable(name) else name) or "技术要求"
                blocks_by_sheet.setdefault(id(views), []).append(self._note_print_region(note, name, value))
        local = print_regions(self, drawing, groups)
        if not blocks_by_sheet:
            return tuple(sorted(local, key=lambda block: block["page"]))
        if len(groups) == 1:
            return (*({"page": 1, **block} for block in blocks_by_sheet[id(groups[0])]), *local)
        sheets = drawing_sheets_in_order(drawing, view_groups=groups)
        general = [{"page": page, "sheet": name, **block} for page, (name, views) in enumerate(sheets, 1)
                   for block in blocks_by_sheet.get(id(views), ())]
        return tuple(sorted(general + local, key=lambda block: block["page"]))

    def drawing_hole_notes(self):
        from .hole_note_print import read

        return read(self, self._qi(self.model, "DrawingDoc"))

    def drawing_pocket_floor_finishes(self):
        from .pocket_floor_finish import read

        return tuple(read(self))

    def drawing_formed_pitches(self):
        props = self.model.Extension.CustomPropertyManager("")
        if TRAY_PITCH_DIMENSION not in (props.GetNames() or ()):
            return ()
        drawing = self._qi(self.model, "DrawingDoc")
        sheets = drawing.GetViews() or ()
        dimensions = [row for sheet in sheets for view in sheet[1:] for row in self._native_view_dimensions(view)]
        self._verify_formed_hole_pitch(props.Get6(TRAY_PITCH_DIMENSION, False)[2], sheets, dimensions, drawing=drawing)
        return tuple(row for row in dimensions if row.get("association_source") == "projected_hole_centers")

    def drawing_shaft_bore_depths(self):
        from .part_drawing_geometry import read_shaft_bore_depths

        return tuple(read_shaft_bore_depths(self))

    def drawing_title_treatment_cells(self):
        from .title_treatment import read

        return tuple(read(self, sheets=getattr(self, "_print_groups", None)))

    def drawing_title_metadata_cells(self):
        from .title_metadata import read

        return tuple(read(self, sheets=getattr(self, "_print_groups", None)))

    def _native_annotation_visible(self, annotation) -> bool:
        if annotation is None or annotation.Visible != self._k("swAnnotationVisible", 1):
            return False
        layer_name = annotation.Layer
        if not layer_name:
            return True
        layer = self.model.GetLayerManager().GetLayer(layer_name)
        return layer is not None and bool(layer.Visible)

    def _native_view_dimensions(self, view, *, include_targets=False, displays=None) -> list[dict]:
        if displays is None:
            displays = view.GetDisplayDimensions() or ()
        return [row for display in displays
                if (row := self._native_view_dimension(display, view, include_targets=include_targets))]

    def _native_angular_dimension(self, display, view) -> dict | None:
        if display.Type2 != self._k("swAngularDimension", 3):
            return None
        annotation = self._qi(display.GetAnnotation(), "Annotation")
        if not self._native_annotation_visible(annotation):
            return None
        dim = self._qi(display.GetDimension2(0), "Dimension")
        if dim is None or not math.isfinite(value := math.degrees(dim.SystemValue)):
            return None
        return {"name": dim.FullName, "view": view.Name, "value_deg": value,
                "associative": bool(self._native_annotation_targets(annotation)),
                "nominal": bool(display.ShowDimensionValue) and not display.GetOverride()}

    def _native_view_dimension(self, display, view, *, include_targets=False) -> dict | None:
        display = self._qi(display, "DisplayDimension")
        kinds = {1: "ordinate", 7: "ordinate", 8: "ordinate", 2: "linear", 11: "linear", 12: "linear",
                 self._k("swDiameterDimension", 6): "diameter"}
        kind = kinds.get(display.Type2)
        annotation = self._qi(display.GetAnnotation(), "Annotation")
        if kind is None or not self._native_annotation_visible(annotation):
            return None
        dim = self._qi(display.GetDimension2(0), "Dimension")
        if dim is None or not math.isfinite(value := float(dim.SystemValue) / MM):
            return None
        # A diameter picked between two side-view edges is a native linear
        # dimension. Its native diameter-symbol prefix identifies the intent.
        get_text = getattr(display, "GetText", None)
        prefix = get_text(self._k("swDimensionTextPrefix", 1)) if kind == "diameter" or (kind == "linear" and get_text) else ""
        projected_diameter = kind == "linear" and isinstance(prefix, str) and "<MOD-DIAM>" in prefix
        if projected_diameter:
            kind = "diameter"
        entities = self._native_annotation_targets(annotation)
        row = {"name": dim.FullName, "view": view.Name, "kind": kind, "value_mm": value,
               "associative": bool(entities),
               "nominal": bool(display.ShowDimensionValue) and not display.GetOverride()}
        if projected_diameter:
            row["projected_diameter"] = True
        if include_targets and (kind == "linear" or projected_diameter) and (targets := self.drawing_dimension_targets(view, entities, annotation)):
            row["attachment_targets"] = targets
        if kind == "linear" or projected_diameter:
            from .section_floor_dimension import _digits

            try:
                tol = self._qi(dim.Tolerance, "DimensionTolerance")
                symmetric = self._k("swTolSYMMETRIC", 4)
                if tol.Type in (symmetric, self._k("swTolBILAT", 2)):
                    precision = display.GetPrimaryTolPrecision2
                    digits = precision() if callable(precision) else precision
                    upper = round(float(tol.GetMaxValue()) / MM, 10)
                    lower = round(float(tol.GetMinValue()) / MM, 10)
                    if (math.isfinite(lower) and math.isfinite(upper) and lower < upper
                            and digits >= _digits((lower, upper))):
                        if tol.Type != symmetric:
                            row["deviations_mm"] = [lower, upper]
                        elif lower == -upper:
                            row["plus_minus_mm"] = upper
            except (AttributeError, TypeError, getattr(getattr(self, "pythoncom", None), "com_error", OSError)):
                pass
        if kind == "diameter":
            row.update(prefix=prefix, suffix=display.GetText(self._k("swDimensionTextSuffix", 2)))
            try:
                tol = self._qi(dim.Tolerance, "DimensionTolerance")
                if tol.Type == self._k("swTolBILAT", 2):
                    lower, upper = tol.GetMinValue, tol.GetMaxValue
                    row["diameter_tolerance"] = {"lower": (lower() if callable(lower) else lower) / MM,
                                                 "upper": (upper() if callable(upper) else upper) / MM}
                    if include_targets:
                        if label := re.fullmatch(r"(?:(\d+)×)?<MOD-DIAM>", (prefix or "").strip()):
                            row["hole_count"] = int(label[1] or 1)
                        row.update(self._toleranced_diameter_witness(display, view, annotation, entities))
            except (AttributeError, TypeError, getattr(self.pythoncom, "com_error", OSError)):
                pass
        return row

    def _toleranced_diameter_witness(self, display, view, annotation, entities):
        role = standard_view_role(view)
        circles = []
        for entity, entity_type in zip(entities, self._annotation_entity_types(annotation)):
            if entity_type != self._k("swSelEDGES", 1):
                continue
            curve = self._qi(self._qi(entity, "Edge").GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                params = curve.CircleParams
                if params and len(params) == 7 and all(math.isfinite(item) for item in params):
                    circles.append({"center_mm": [value / MM for value in params[:3]], "diameter_mm": 2 * params[6] / MM})
        precision = display.GetPrimaryTolPrecision2
        return {"view_role": role, "attached_circles": circles,
                "diameter_tolerance_precision": precision() if callable(precision) else precision}

    @staticmethod
    def _native_annotation_targets(annotation):
        if annotation.IsDangling():
            return ()
        entities = annotation.GetAttachedEntities3() or ()
        return entities if all(entity is not None for entity in entities) else ()

    def drawing_annotation_references(self, *, tolerances_only=False, precision_only=False) -> list[dict]:
        from .gtol import measure_single_frame, snapshot as tolerance_snapshot

        drawing = self._qi(self.model, "DrawingDoc")
        sheets = {name.casefold(): number for number, name in enumerate(drawing.GetSheetNames() or (), 1)}
        kinds = {self._k("swGTol", 5): "gtol"}
        if not tolerances_only:
            kinds[self._k("swDatumTag", 2)] = "datum"
            kinds[self._k("swSFSymbol", 7)] = "surface_finish"
        if not (tolerances_only or precision_only):
            kinds.update({self._k("swDisplayDimension", 4): "dimension", self._k("swNote", 6): "note"})
        items = []
        seen_sheets = set()
        for views in drawing.GetViews() or ():
            sheet = sheets[views[0].GetName2().casefold()]
            if sheet in seen_sheets:
                raise OpFailed(f"SolidWorks returned sheet {sheet} more than once")
            seen_sheets.add(sheet)
            for index, view in enumerate(views):
                for annotation in view.GetAnnotations() or ():
                    kind = kinds.get(annotation.GetType())
                    if kind is None or not self._native_annotation_visible(annotation):
                        continue
                    entities = annotation.GetAttachedEntities3() or ()
                    dangling = bool(annotation.IsDangling())
                    if kind == "note" and not entities and not dangling:
                        continue
                    targets = self._annotation_target_ids(view, entities, annotation)
                    row = {"kind": kind, "id": annotation.GetName(), "sheet": sheet, "view": view.GetName2(),
                           "references": len(entities), "dangling": dangling, "targets": targets}
                    if kind == "gtol":
                        gtol = self._qi(annotation.GetSpecificAnnotation(), "Gtol")
                        row["content"] = tolerance_snapshot(gtol)
                        if measured := measure_single_frame(row["content"], self._drawing_length_to_mm()):
                            row["tolerance"] = measured
                    elif kind == "datum":
                        tag = self._qi(annotation.GetSpecificAnnotation(), "DatumTag")
                        row["content"] = {"label": tag.GetLabel()}
                    elif kind == "surface_finish":
                        symbol = self._qi(annotation.GetSpecificAnnotation(), "SFSymbol")
                        content = self._surface_finish_content(symbol, sheet_level=index == 0)
                        if content.get("scope") == "general":
                            content["leaders"] = int(annotation.GetLeaderCount())
                        row["content"] = content
                    items.append(row)
        if seen_sheets != set(sheets.values()) or not seen_sheets:
            raise OpFailed("SolidWorks did not return all native drawing sheets for annotation readback")
        return items

    def _annotation_entity_types(self, annotation):
        get_types = getattr(annotation, "GetAttachedEntityTypes", None)
        return (get_types() or ()) if callable(get_types) else ()

    def _annotation_target_ids(self, view, entities, annotation=None):
        types = self._annotation_entity_types(annotation)
        return [self._annotation_target_id(view, entity, types[i] if i < len(types) else None)
                if entity is not None else None for i, entity in enumerate(entities)]

    def _is_flat_sketch_attachment(self, entity, entity_type):
        if entity_type is not None:
            return entity_type == self._k("swSelEXTSKETCHSEGS", 24)
        # Cold flat views can return a sketch attachment without its selection type.
        supports = getattr(type(self.sw), "supports_interface", None)
        return supports is not None and supports(self.sw, "ISketchSegment", entity)

    def _annotation_target_id(self, view, entity, entity_type=None) -> str | None:
        try:
            extension = self.model.Extension
            target = self._persistent_annotation_id(extension, entity)
            if target is not None:
                return json.dumps(["", target])

            # Centerlines and silhouettes are generated in the drawing, as are
            # the bend segments in a flat-pattern view.
            if entity_type in (self._k("swSelCENTERLINES", 103), self._k("swSelSILHOUETTES", 46)):
                return None
            is_flat = getattr(view, "IsFlatPatternView", None)
            if callable(is_flat) and is_flat() and self._is_flat_sketch_attachment(entity, entity_type):
                return None
            if entity_type == self._k("swSelSKETCHPOINTS", 11) and view.GetWitnessGeomInfo():
                return None

            model = view.ReferencedDocument
            while model is None and (view := view.GetBaseView()) is not None:
                model = view.ReferencedDocument
            if model is not None and (path := model.GetPathName()) and Path(path).suffix.casefold() == ".sldprt":
                # The part-document fallback is only safe for a part view. It cannot identify assembly occurrences.
                extension = model.Extension
                corresponding = extension.GetCorresponding2(entity)
                if corresponding is not None and (target := self._persistent_annotation_id(extension, corresponding)) is not None:
                    return json.dumps([str(Path(path).resolve()), target])
        except (AttributeError, TypeError, ValueError, getattr(self.pythoncom, "com_error", OSError)):
            return None
        return None

    def drawing_dimension_targets(self, view, entities, annotation=None) -> list[str]:
        """Use drawing and registered model roles so identities survive reference relocation."""
        targets = []
        for identity in self._annotation_target_ids(view, entities, annotation):
            if identity is None:
                return []
            owner, token = json.loads(identity)
            targets.append(json.dumps(["model" if owner else "drawing", token]))
        return targets

    def _persistent_annotation_id(self, extension, entity) -> str | None:
        try:
            raw = extension.GetPersistReference3(entity)
            target = bytes(raw).hex() if raw else None
        except (AttributeError, TypeError, ValueError, getattr(self.pythoncom, "com_error", OSError)):
            return None
        return target if target and self._compare_persistent_ids(extension, target, target) is True else None

    def _same_annotation_target(self, before: str, after: str) -> bool | None:
        before_path, first = json.loads(before)
        after_path, second = json.loads(after)
        if before_path != after_path:
            return False if before_path and after_path else None
        document = self.sw.GetOpenDocumentByName(after_path) if after_path else self.model
        return None if document is None else self._compare_persistent_ids(document.Extension, first, second)

    def _compare_persistent_ids(self, extension, before: str, after: str) -> bool | None:
        try:
            typed = self.pythoncom.VT_ARRAY | self.pythoncom.VT_UI1
            first = self.win32.VARIANT(typed, bytes.fromhex(before))
            second = self.win32.VARIANT(typed, bytes.fromhex(after))
            result = extension.IsSamePersistentID(first, second)
        except (AttributeError, TypeError, ValueError, getattr(self.pythoncom, "com_error", OSError)):
            return None
        return {1: True, 0: False}.get(result)

    def verify_drawing_annotation_references(self, baseline: list[dict], *, precision_only=False) -> dict:
        rows = self.drawing_annotation_references(precision_only=True) if precision_only else self.drawing_annotation_references()
        return annotation_reference_report(rows, baseline,
                                           same_target=self._same_annotation_target)

    def op_check_drawing_annotation_references(self, baseline: list[dict]) -> dict:
        report = self.verify_drawing_annotation_references(baseline)
        self.readback["annotation_references"] = report
        if report["dangling"]:
            raise OpFailed(f"{report['dangling']} drawing annotations lost or changed native references")
        return report

    def _native_note_leader_diameters(self, annotation) -> list[float]:
        if not annotation.GetLeaderCount() or not (entities := self._native_annotation_targets(annotation)):
            return []
        types = annotation.GetAttachedEntityTypes() or ()
        diameters = []
        for entity, kind in zip(entities, types):
            if kind != self._k("swSelEDGES", 1):
                continue
            curve = self._qi(self._qi(entity, "Edge").GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                params = curve.CircleParams
                if params and len(params) == 7 and math.isfinite(params[6]) and params[6] > 0:
                    diameters.append(round(2 * params[6] / MM, 6))
        return diameters

    def _native_view_notes(self, view, *, source_text=False, identity_sheet: int | None = None) -> list[dict[str, Any]]:
        notes = []
        view_name = None
        note = view.GetFirstNote()
        for _ in range(5000):
            if note is None:
                break
            annotation = note.GetAnnotation()
            if self._native_annotation_visible(annotation):
                row = {"text": str(note.PropertyLinkedText if source_text else note.GetText()),
                       "circular_leader_diameters_mm": self._native_note_leader_diameters(annotation)}
                if identity_sheet is not None:
                    name = getattr(annotation, "GetName", None)
                    if not notes:
                        get_view_name = getattr(view, "GetName2", None)
                        view_name = get_view_name() if callable(get_view_name) else view.Name
                    row.update(id=name() if callable(name) else None,
                               view=view_name, sheet=identity_sheet,
                               symbolic_text=str(getattr(note, "PropertyLinkedText", "") or row["text"]))
                notes.append(row)
            note = note.GetNext()
        return notes

    def op_check_through_hole_callouts(self):
        sheets = self._qi(self.model, "DrawingDoc").GetViews() or ()
        notes = [note for sheet in sheets for view in sheet for note in self._native_view_notes(view)]
        if not any(note["circular_leader_diameters_mm"] for note in notes):
            return
        errors = check_through_hole_callouts(notes, self._drawing_length_to_mm())
        if errors:
            raise OpFailed("\n".join(errors))

    def _drawing_length_to_mm(self):
        units = self.model.GetUnits() or ()
        # GetUnits()[0] is swLengthUnit_e. Feet-and-inches has no single decimal scale.
        length_to_mm = {0: 1.0, 1: 10.0, 2: 1000.0, 3: 25.4, 4: 304.8, 6: 1e-7, 7: 1e-6, 8: .001, 9: .0254, 10: .0000254}
        return length_to_mm.get(units[0]) if units else None

    def _dim_value(self, dd, dim) -> tuple[float, str]:
        is_ang = dd.Type2 in {self._k("swAngularDimension", 3), self._k("swAngularOrdinateDimension", 16)}
        v = float(dim.SystemValue)
        return (round(math.degrees(v), 6), "deg") if is_ang else (round(v / MM, 6), "mm")

    def _inspect_component(self, c):
        # IsSuppressed also returns True for lightweight components. Use the
        # state API used by native_references and retain the exact SW reading.
        state = c.GetSuppression2()
        if type(state) is not int or state not in (0, 1, 2, 3, 4):
            raise OpFailed(f"cannot verify component {c.Name2}: GetSuppression2 returned {state!r}")
        path = str(c.GetPathName())
        item = {"instance": c.Name2, "file": path, "code": Path(path).stem,
                "suppressed": state == self._k("swComponentSuppressed", 0), "suppression_state": state}
        if isinstance(configuration := getattr(c, "ReferencedConfiguration", None), str) and configuration:
            item["configuration"] = configuration
        return item

    def op_inspect(self, requested_dimensions: dict[str, str] | None = None, wall_features: list[str] | None = None,
                   tap_layout: bool = False):
        """特征树（名称/类型/压缩/父特征）、尺寸（全名/值/是否从动）、方程式与全局变量、属性、材料、质量。"""
        m = self.model
        feats, dims = [], {}
        kind = {self.c.swDocPART: "part", self.c.swDocASSEMBLY: "assembly", self.c.swDocDRAWING: "drawing"}.get(m.GetType())
        if kind is None:  # 类型读不到时按文件后缀
            suffix = Path(str(self.saved_path or m.GetPathName() or "")).suffix.upper()
            kind = {".SLDASM": "assembly", ".SLDDRW": "drawing"}.get(suffix, "part")

        def read_dimensions(feature):
            dd = feature.GetFirstDisplayDimension()
            while dd is not None:
                dim = dd.GetDimension2(0)
                if dim is not None:
                    val, unit = self._dim_value(dd, dim)
                    dims[dim.FullName] = {"name": dim.FullName, "value": val, "unit": unit, "feature": feature.Name,
                                          "driven": bool(dim.DrivenState == getattr(self.c, "swDimensionDriven", -99))}
                dd = feature.GetNextDisplayDimension(dd)

        absorbed_sketches = []
        f = m.FirstFeature()
        while f is not None:
            suppression_known = True
            try:
                state = f.IsSuppressed()
                suppression_known = state is not None
                sup = bool(state)
            except Exception:  # noqa: BLE001
                suppression_known = False
                sup = False
            try:
                parents = [x.Name for x in (f.GetParents() or [])]
            except Exception:  # noqa: BLE001
                parents = []
            feats.append({"name": f.Name, "type": f.GetTypeName2(), "suppressed": sup, "parents": parents})
            if kind == "part" and feats[-1]["type"] == "HoleWzd" and not sup:
                from .hole_wizard import definition

                feats[-1]["hole_definition"] = definition(self, f) if suppression_known else {"status": "unknown_suppression"}
                hole = feats[-1]["hole_definition"]
                if tap_layout and hole.get("type") == "tapped" and hole["status"] == "read":
                    from .tap_layout import read_tap

                    feats[-1]["tap_measurement"] = read_tap(self, f)
                if suppression_known and wall_features and feats[-1]["name"] in wall_features:
                    from .hole_faces import read_faces

                    feats[-1]["hole_faces"] = read_faces(self, f, counterbore=hole.get("type") == "counterbore")
            read_dimensions(f)
            if kind == "part":
                sub = f.GetFirstSubFeature()
                while sub is not None:
                    if sub.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
                        absorbed_sketches.append(sub)
                    sub = sub.GetNextSubFeature()
            f = f.GetNextFeature()
        for sketch in absorbed_sketches:
            read_dimensions(sketch)
        for name, unit in (requested_dimensions or {}).items():
            if name not in dims and (dim := m.Parameter(name)) is not None:
                value = float(dim.SystemValue)
                value = math.degrees(value) if unit == "deg" else value / MM
                dims[name] = {"name": name, "value": round(value, 6), "unit": unit, "feature": None,
                              "driven": dim.DrivenState == getattr(self.c, "swDimensionDriven", -99)}
        eqm = m.GetEquationMgr()
        equations, variables = [], []
        for i in range(eqm.GetCount()):
            text = str(eqm.Equation(i))
            lhs, _, rhs = text.partition("=")
            lhs = lhs.strip().strip('"')
            if eqm.GlobalVariable(i):
                variables.append({"name": lhs, "value": float(eqm.Value(i)), "equation": text})
            else:
                equations.append({"lhs": lhs, "rhs": rhs.strip(), "index": i})
        mgr = m.Extension.CustomPropertyManager("")
        props = []
        for n in (mgr.GetNames() or []):
            res = mgr.Get6(n, False)
            if isinstance(res, tuple) and len(res) > 2:
                props.append({"name": n, "value": str(res[2]), "raw_value": str(res[1])})
            else:
                props.append({"name": n, "value": str(res)})
        info = {"kind": kind, "features": feats, "dimensions": list(dims.values()), "equations": equations, "variables": variables,
                "properties": props}
        if kind in ("part", "assembly"):
            config = getattr(getattr(m, "ConfigurationManager", None), "ActiveConfiguration", None)
            if isinstance(config_name := getattr(config, "Name", None), str) and config_name:
                info["configuration"] = config_name
        info["references"] = [x["name"] for x in feats if x["type"] in ("CoordSys", "RefPlane", "RefAxis", "RefPoint")]
        if info["kind"] == "assembly":
            info["components"] = [self._inspect_component(c) for c in (m.GetComponents(True) or [])]
            from .assembly_center import assembly_center

            mp = m.Extension.CreateMassProperty()
            info["mass_kg"] = round(float(mp.Mass), 4)
            info["assembly_center"] = assembly_center(m, mp, info)
        if info["kind"] == "part":
            from .plate import position_variables

            locations = position_variables(self)
            if {row["name"].casefold() for row in locations} & {row["name"].casefold() for row in variables}:
                raise OpFailed("SolidWorks global variables collide with managed plate location controls")
            variables.extend(locations)
            got = m.GetMaterialPropertyName2("", "")
            info["material"] = got[0] if got else ""
            mp = m.Extension.CreateMassProperty()
            # Read mass first, before volume can initialize a unit-density calculation.
            mass = float(mp.Mass)
            info["mass_kg"] = round(mass, 4)
            try:
                volume = float(mp.Volume)
                if volume > 0 and math.isfinite(volume) and mass > 0 and math.isfinite(mass / volume):
                    info["volume_mm3"] = volume / MM ** 3
                    info["effective_density_kg_m3"] = mass / volume
            except (AttributeError, TypeError, ValueError, getattr(self.pythoncom, "com_error", OSError)):
                pass  # A missing volume does not invalidate an independently readable mass.
            box = m.GetPartBox(True)
            info["bbox_mm"] = [round((box[i + 3] - box[i]) / MM, 3) for i in range(3)] if box else None
        self.readback.setdefault("inspect", []).append(info)
        return {"features": len(feats), "dimensions": len(dims)}

    def op_set_dimension(self, name: str, value: float, unit: str = "mm"):
        dim = self.model.Parameter(name)
        if dim is None:
            raise OpFailed(f"dimension {name} not found")
        sv = math.radians(value) if unit == "deg" else value * MM
        err = dim.SetSystemValue3(sv, self.c.swSetValue_InThisConfiguration, None)
        if err not in (0, None):
            raise OpFailed(f"SetSystemValue3({name}) returned {err}")
        return {}

    def op_set_variable(self, name: str, value: float):
        eqm = self.model.GetEquationMgr()
        for i in range(eqm.GetCount()):
            if eqm.GlobalVariable(i) and str(eqm.Equation(i)).split("=")[0].strip().strip('"') == name:
                eqm.SetEquation(i, f'"{name}" = {value:.17g}')
                return {"index": i}
        raise OpFailed(f"global variable {name} not found")

    def op_verify_edit_values(self, edits: list[dict], configuration: str | None = None):
        from ...edit import parse_edits, verify_edit_values

        info = self.readback["inspect"][-1]
        if configuration is not None and info.get("configuration") != configuration:
            raise OpFailed(f"SolidWorks opened configuration {info.get('configuration')!r}, expected {configuration!r}")
        names = {code: choice[1] for code, choice in self.material_map.items()}
        return {"commands": verify_edit_values(info, parse_edits(edits), material_names=names)}

    def op_suppress(self, feature: str, suppressed: bool = True):
        self.model.ClearSelection2(True)
        if not self.model.Extension.SelectByID2(feature, "BODYFEATURE", 0, 0, 0, False, 0, None, 0):
            raise OpFailed(f"cannot select feature {feature}")
        ok = self.model.EditSuppress2() if suppressed else self.model.EditUnsuppress2()
        if not ok:
            raise OpFailed(f"{'EditSuppress2' if suppressed else 'EditUnsuppress2'} failed")
        return {}

    def op_replace_component(self, instance: str, file: str, all_instances: bool = False):
        """选中实例 → IAssemblyDoc.ReplaceComponents2（重新附加配合）；配合断开由随后的重建错误检查发现。"""
        self.model.ClearSelection2(True)
        title = self.model.GetTitle().rsplit(".", 1)[0]
        if not self.model.Extension.SelectByID2(f"{instance}@{title}", "COMPONENT", 0, 0, 0, False, 0, None, 0):
            raise OpFailed(f"cannot select component {instance}")
        if not self.model.ReplaceComponents2(file, "", all_instances, 0, True):
            raise OpFailed(f"ReplaceComponents2 failed for {instance} → {file}")
        return {}

    def op_count_dangling(self, require_clear=False, *, include_details=False, sheets=None):
        drawing = self._qi(self.model, "DrawingDoc")
        by_sheet = []
        n = 0
        if sheets is None:
            sheets = drawing.GetViews() or ()
        for views in sheets:
            affected = []
            for view in views:
                for annotation in view.GetAnnotations() or ():
                    try:
                        if annotation.IsDangling():
                            n += 1
                            if include_details:
                                affected.append((view, self._qi(annotation, "Annotation")))
                    except Exception:  # noqa: BLE001
                        if require_clear or include_details:
                            raise
            if affected:
                by_sheet.append((views[0].GetName2(), affected))
        result = {"dangling": n}
        if include_details:
            result["dangling_annotations"] = self._describe_dangling(drawing, by_sheet) if by_sheet else []
        self.readback["dangling"] = n
        if require_clear and n:
            raise OpFailed(f"drawing has {n} dangling annotation(s)")
        return result

    def _describe_dangling(self, drawing, by_sheet):
        rows = []
        original = current = drawing.GetCurrentSheet().GetName()
        try:
            for name, affected in by_sheet:
                if name != current:
                    if not drawing.ActivateSheet(name):
                        raise OpFailed(f"could not inspect dangling annotations on sheet {name}")
                    current = name
                _, width, height = drawing.GetCurrentSheet().GetSize()
                if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                    raise OpFailed(f"could not measure drawing sheet {name}")
                for view, annotation in affected:
                    position = (annotation.GetPosition() or ())[:2]
                    measured = len(position) == 2 and all(math.isfinite(value) for value in position)
                    rows.append({
                        "sheet": name, "view": view.GetName2(), "id": annotation.GetName(),
                        "annotation_type": annotation.GetType(),
                        "visible": self._native_annotation_visible(annotation),
                        "position_mm": [value / MM for value in position] if measured else None,
                        "anchor_on_page": (0 <= position[0] <= width and 0 <= position[1] <= height)
                        if measured else None,
                    })
        finally:
            if drawing.GetCurrentSheet().GetName() != original and not drawing.ActivateSheet(original):
                raise OpFailed(f"could not restore drawing sheet {original}")
        return rows

    def op_save_document(self):
        res = self.model.Save3(self.c.swSaveAsOptions_Silent, 0, 0)
        ok, errors, warnings = res if isinstance(res, tuple) else (res, 0, 0)
        if not ok or errors:
            raise OpFailed(f"Save3 failed for {self.saved_path}, errors={errors}, warnings={warnings}")
        if self.readback.get(TUBE_ROWS):
            from .tube_drawing import verify_saved

            # A refresh can defer its PDF. Check persistence even when no export follows.
            self._reopen_saved_drawing()
            verify_saved(self)
        return {"path": str(self.saved_path)}

    def op_close_document(self):
        close_document(self.sw, self)
        return {}

    def _print_drawing_pdf(self, output: Path) -> None:
        import pywintypes
        import win32print

        driver = "Microsoft Print to PDF"
        try:
            queues = win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL, None, 2)
        except pywintypes.error as exc:
            raise OpFailed(f"could not enumerate local PDF printers: {exc}") from exc
        printer = next((item["pPrinterName"] for item in queues
                        if item["pDriverName"].casefold() == driver.casefold()
                        and item["pPortName"].upper() in {"PORTPROMPT:", "FILE:"}), None)
        if printer is None:
            raise OpFailed("local Microsoft Print to PDF queue is unavailable")
        sheets = native_sheet_sizes(self._qi(self.model, "DrawingDoc"))
        self.model.ClearSelection2(True)
        extension = self.model.Extension
        spec = self._qi(extension.GetPrintSpecification(), "PrintSpecification")
        spec.PrintToFile = True
        spec.NumberOfCopies = 1
        spec.ResetPrintRange()
        spec.AddPrintRange(1, len(sheets))
        extension.PrintOut4(printer, str(output), spec)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with output.open("rb") as stream:
                    stream.seek(max(0, output.stat().st_size - 1024))
                    finished = stream.read().rstrip().endswith(b"%%EOF")
            except (FileNotFoundError, PermissionError):
                finished = False
            if finished:
                inspect_native_drawing_pdf(output, sheets)
                self.readback["pdf_export_method"] = "virtual_print"
                return
            time.sleep(.25)
        raise OpFailed("the virtual PDF printer did not finish writing the file")

    # ---------- 保存/导出 ----------
    def _prepare_part_preview(self):
        """Hide only generated planes and coordinate systems in the new part."""
        hidden = self._k("swVisibilityStateHide", 1)
        report = {"hidden": [], "unconfirmed": []}
        for name, kind in self._preview_refs.items():
            self.model.ClearSelection2(True)
            try:
                feature = self._qi(self.features[name], "Feature")
                if feature.Name != name or feature.GetTypeName2() != kind:
                    report["unconfirmed"].append(name)
                    continue
                if feature.Visible != hidden and feature.Select2(False, 0):
                    self.model.BlankRefGeom()
                report["hidden" if feature.Visible == hidden else "unconfirmed"].append(name)
            except Exception:
                # Visibility is cosmetic. Keep the model and expose any unresolved names.
                report["unconfirmed"].append(name)
            finally:
                self.model.ClearSelection2(True)
        if report["hidden"]:
            try:
                self.model.ViewZoomtofit2()
                self.model.GraphicsRedraw2()
            except Exception as exc:
                report["redraw_error"] = type(exc).__name__
        return report

    def op_save_as(self, name: str, ext: str):
        path = self.out_dir / f"{name}{ext}"
        preview = None
        if ext.upper() == ".SLDPRT" and getattr(self, "_preview_part", None) is self.model:
            self._preview_part = None
            if self._preview_refs:
                preview = self._prepare_part_preview()
        err = self.model.SaveAs3(str(path), 0, self.c.swSaveAsOptions_Silent)
        if err != 0 or not path.exists():
            raise OpFailed(f"SaveAs3 error {err} for {path}")
        _LOG.info("SolidWorks 已保存 %s", path)
        if isinstance(getattr(self.sw, "own_files", None), set):
            self.sw.own_file(path)
        self.saved_path = path
        if ext.upper() in (".SLDPRT", ".SLDASM"):
            self._save_thumbnail(name)
        if ext.upper() == ".SLDDRW" and self.readback.get("balloon_items"):
            self._generated_balloon_sheet = path
        return {"path": str(path), **({"preview_refs": preview} if preview else {})}

    def _save_thumbnail(self, name: str) -> None:
        """存盘之后再转视角截图，不改已存的文件。取不到图只记日志。"""
        bitmap = self.out_dir / f"{name}.thumbnail.bmp"
        try:
            self.model.ShowNamedView2("", 7)  # swIsometricView；按编号选，与界面语言无关
            self.model.ViewZoomtofit2()
            if not self.model.SaveBMP(str(bitmap), *thumbnails.SIZE):
                raise OSError("SaveBMP 返回失败")
            thumbnails.store(bitmap, thumbnails.path_for(self.out_dir, name))
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("%s 没有截到缩略图：%s: %s", name, type(exc).__name__, exc)
            thumbnails.path_for(self.out_dir, name).unlink(missing_ok=True)  # 旧图不能冒充这次的结果
        finally:
            bitmap.unlink(missing_ok=True)

    def _reopen_saved_drawing(self):
        source = str(self.saved_path)
        self.op_close_document()
        if self.sw.GetOpenDocumentByName(source) is not None:
            raise OpFailed(f"SolidWorks did not close {self.saved_path.name} before drawing verification")
        self.op_open_document(source, readonly=True)

    def op_export(self, format: str, reopen_saved: bool = False, *, print_plan=None, required: bool = False,
                  reverse_counterbores=(), expected_notes=(), expected_deviations=(), expected_hole_table=None,
                  expected_corners=(), expected_hole_dimensions=None, expected_flange_pin=None, expected_bend=None):
        path = self.saved_path.with_suffix("." + format)
        if format == "pdf" and reopen_saved and print_plan and (source := print_plan.get("assembly_source")):
            from .assembly_drawing import verify_print_source

            # Bind native occurrence names before close. File and position sets
            # alone cannot distinguish two identical brackets that traded places.
            bindings = {}
            verify_print_source(self, source, capture=bindings)
            print_plan = {**print_plan, "assembly_source": {**source, "bindings": bindings}}
        if reopen_saved or (format == "pdf" and (self.readback.get("title_treatment_cells")
                                                 or self.readback.get("title_metadata_cells"))):
            # Drawing selection and zoom can leave stale graphics in a new view.
            self._reopen_saved_drawing()
        if expected_bend is not None:
            if not reopen_saved or format != "pdf":
                raise OpFailed("bend review requires reopening the saved drawing")
            self.readback["saved_bend_review"] = self.op_verify_bend_review(**expected_bend)
        counts, pitch_labels, ordinate_labels = {}, [], []
        if expected_flange_pin:
            from .shaft_drawing import verify_saved_pin

            if not reopen_saved or format != "pdf":
                raise OpFailed("Flanged pin verification requires a reopened drawing")
            self.readback["saved_flange_pin_dimensions"] = verify_saved_pin(self, expected_flange_pin)
        if expected_hole_dimensions:
            from .hole_dimensions import verify_saved

            if not reopen_saved or format != "pdf":
                raise OpFailed("Hole dimension verification requires a reopened drawing")
            saved_dimensions = verify_saved(self, expected_hole_dimensions)
            pitch_labels = saved_dimensions["pitch_labels"]
            ordinate_labels = saved_dimensions["ordinate_labels"]
            counts = {row["ref"]: row["hole_count"] for row in saved_dimensions["diameters"] if row["hole_count"] > 1}
            if counts and not expected_deviations:
                raise OpFailed("Missing deviation print plan for repeated holes")
        if expected_hole_table is not None:
            from .plate_hole_table import verify_generated

            if not reopen_saved or format != "pdf":
                raise OpFailed("Generated hole table verification requires a reopened drawing")
            from .hole_tag_retry import adjusted

            expected_hole_table = adjusted(expected_hole_table, self.readback.get("hole_tag_retry"))
            self.readback["saved_hole_table"] = verify_generated(self, expected_hole_table)
            if not self.readback.get("hole_table_region"):
                raise OpFailed("Missing printed hole table region")
        inspection = self.export_copy(path, format, print_plan=print_plan, inspect_notes=format == "pdf",
                                      **({"expected_corners": expected_corners} if expected_corners else {}),
                                      **({"expected_notes": expected_notes} if expected_notes else {}),
                                      **({"view_tags": expected_hole_table["tags"]} if expected_hole_table else {}),
                                      **({"expected_deviations": expected_deviations} if expected_deviations else {}),
                                      **({"expected_hole_counts": counts} if counts else {}),
                                      **({"expected_pitch_labels": pitch_labels} if pitch_labels else {}),
                                      **({"expected_ordinate_labels": ordinate_labels} if ordinate_labels else {}),
                                      **({"reverse_counterbores": reverse_counterbores} if reverse_counterbores else {}))
        if expected_hole_dimensions and inspection is not None:
            inspection["saved_hole_dimensions"] = saved_dimensions
        if expected_flange_pin and inspection is not None:
            inspection["saved_flange_pin_dimensions"] = self.readback["saved_flange_pin_dimensions"]
        if expected_hole_table is not None and inspection is not None:
            inspection["saved_hole_table"] = self.readback["saved_hole_table"]
        if (format == "pdf" and required and reopen_saved and print_plan and print_plan.get("balloon_items")
                and self.saved_path == getattr(self, "_generated_balloon_sheet", None)
                and inspection and inspection.get("balloon_frame_print")):
            from .bom_balloon_repair import finish_generated_sheet

            inspection = finish_generated_sheet(self, path, print_plan, inspection)
        if expected_notes:
            from ...pdf_delivery import verify_planned_notes

            try:
                proof = verify_planned_notes(expected_notes, (inspection or {}).get("technical_note_print_checks", ()))
            except ValueError as exc:
                raise OpFailed(str(exc)) from exc
            inspection["planned_note_check"] = proof
        self.readback.setdefault("exports", []).append(str(path))
        result = {"path": str(path)}
        if format == "pdf" and self.readback.get("pdf_export_method") == "virtual_print":
            result["method"] = "virtual_print"
            result["save_as_error"] = self.readback["pdf_export_save_as_error"]
            if result["save_as_error"] == 0:
                result["reason"] = "hole_note_print"
        if inspection is not None:
            self.readback["drawing_pdf_inspection"] = inspection
            result["inspection"] = inspection
        return result

    def _inspect_print_output(self, output, destination, plan):
        try:
            if source := plan.get("assembly_source"):
                from .assembly_drawing import verify_print_source

                bom_checks = {}
                assembly_config = verify_print_source(self, source, bom_checks=bom_checks)
            with output.open("rb") as stream:
                print_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            views = plan["views"]
            outlines = self._saved_print_view_regions(views) if getattr(self, "readback", {}).get("print_view_names") else {}
            if outlines:
                views = [outlines.get(view["type"], view) for view in views]
            inspection = inspect_drawing_pdf(output, tuple(plan["sheet_size_mm"]), expected_views=views)
            for result in inspection.get("printed_views", ()):
                if (region := outlines.get(result["view"])) and "native_outline_mm" in region:
                    result["native_outline_mm"] = region["native_outline_mm"]
                    result["layout_size_mm"] = region["layout_size_mm"]
            if plan["expects_bom"]:
                tables = self.drawing_bom_table_layouts()
                if not tables:
                    raise OpFailed("Saved SolidWorks drawing has no visible native BOM table")
                checks = verify_bom_print(output, tables)
                if pages := sorted({check["page"] for check in checks if check.get("frame_gap_mm", 0) < -.1}):
                    raise OpFailed(f"Printed BOM extends outside the sheet frame on pages {pages}")
                inspection["bom_print_checks"] = checks
                if binding := self.readback.get("trial_bom_binding"):
                    from .trial_bom import verify_headers

                    verify_headers(checks, binding)
                    inspection["trial_bom_binding"] = binding
                if expected := plan.get("workspace_bom_cells"):
                    fields = {(cell["item"], cell["field"]): cell for report in inspection["bom_print_checks"]
                              for cell in (report.get("content") or {}).get("cells", ()) if not cell["header"]}
                    for item, row in expected.items():
                        for field, value in row.items():
                            cell = fields.get((item, field), {})
                            words = str(value).split()
                            observed = cell.get("line_wrap", {}).get("text", cell.get("printed", ""))
                            if (cell.get("status") != "verified" or str(observed).split() != words
                                    or not isinstance(cell.get("expected"), str) or cell["expected"].split() != words):
                                raise OpFailed(f"Saved SolidWorks BOM item {item} {field} differs from its workspace part: "
                                               f"printed {cell.get('printed')!r}, native {cell.get('expected')!r}, "
                                               f"expected {value!r}")
            if expected_items := plan.get("balloon_items"):
                from .bom_balloon_repair import locations

                balloons = locations(self, self._qi(self.model, "DrawingDoc"), circular_only=True)
                if Counter(expected_items) != Counter(row["item"] for row in balloons):
                    actual_items = [row["item"] for row in balloons]
                    raise OpFailed(f"Saved SolidWorks BOM balloons differ from the plan ({expected_items} vs {actual_items})")
                if children := plan.get("balloon_children"):
                    from .assembly_drawing import verify_child_balloons

                    verify_child_balloons(self, children, self.readback.get("balloon_children", {}),
                                          plan.get("child_identities"))
                    inspection["balloon_children"] = dict(self.readback["balloon_children"])
                inspection["balloon_frame_print"] = verify_balloon_frame_print(output, balloons)
            with output.open("rb") as stream:
                inspection.update(file=str(destination), sha256=hashlib.file_digest(stream, "sha256").hexdigest())
            if print_digest != inspection["sha256"]:
                raise OpFailed("PDF changed during assembly print inspection" if source
                               else "PDF changed during drawing print inspection")
            if source:
                inspection["assembly_configuration"] = assembly_config
                if bom_checks:
                    if expected_items:
                        from .assembly_drawing import verify_pinned_balloon_print

                        verify_pinned_balloon_print(bom_checks, inspection["balloon_frame_print"])
                    inspection["pinned_bom_checks"] = bom_checks
            return inspection
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise OpFailed(f"{destination.name} failed print validation: {exc}") from exc

    def _saved_print_view_regions(self, views):
        names = self.readback["print_view_names"]
        native_views = {}
        view = self.model.GetFirstView().GetNextView()  # Skip the sheet view.
        while view is not None:
            native_views[str(view.Name)] = view
            view = view.GetNextView()
        measured = {}
        for planned in views:
            role = planned["type"]
            if role not in names:
                continue
            name, scale = names[role]
            view = native_views.get(name)
            if view is None or not math.isclose(view.ScaleDecimal, scale, rel_tol=0., abs_tol=1e-6):
                raise OpFailed(f"saved drawing lost the planned {role} view or scale")
            bounds = [value / MM for value in view.GetOutline()]
            if role in ("left", "right"):
                from .assembly_drawing import assembly_isometric_samples

                position = [value / MM for value in view.Position[:2]]
                if standard_view_role(view) != role or math.dist(position, planned["origin_on_sheet"]) > .05:
                    raise OpFailed(f"saved drawing lost the planned {role} orientation or position")
                if samples := assembly_isometric_samples(self, view):
                    measured[role] = dict(planned, native_outline_samples_mm=samples)
                continue
            measured[role] = drawing_view_with_native_outline(planned, bounds)
            if role == "iso":
                from .part_drawing_geometry import part_isometric_samples

                if samples := part_isometric_samples(self, view):
                    measured[role]["native_outline_samples_mm"] = samples
        self.readback["print_view_regions"] = measured
        return measured

    def _checked_hole_notes(self, output, notes, *, allow_fallback, inspect_notes, verify):
        try:
            return verify(output, notes)
        except HoleNotePrintError as error:
            if allow_fallback:
                # Keep the first export for review if the printer cannot repair it.
                candidate = output.with_name(f"virtual-{output.name}")
                try:
                    self._print_drawing_pdf(candidate)
                    repaired = verify(candidate, notes)
                    if all(before["status"] == "unmeasured" or after["status"] == "verified"
                           for before, after in zip(error.checks, repaired, strict=True)):
                        candidate.replace(output)
                        self.readback["pdf_export_save_as_error"] = 0
                        return repaired
                except (OpFailed, AttributeError, ImportError, OSError, ValueError,
                        getattr(self.pythoncom, "com_error", OSError)) as exc:
                    self.readback["hole_note_virtual_print_error"] = str(exc)
                self.readback.pop("pdf_export_method", None)
            if inspect_notes:
                raise OpFailed(str(error)) from error
            return error.checks

    def export_copy(self, destination: Path, fmt: str, *, print_plan=None, inspect_notes=False, reverse_counterbores=(),
                    expected_deviations=(), view_tags=None, expected_notes=(), expected_corners=(),
                    expected_hole_counts=None, expected_pitch_labels=(), expected_ordinate_labels=()):
        title_cells, metadata_cells = (), ()
        shaft_diameters, bore_depths = [], ()
        tube_notes = tube_digest = None
        suffix = self.saved_path.suffix.upper() if self.saved_path is not None else ""
        saved_drawing = suffix == ".SLDDRW"
        if fmt == "pdf":
            self.readback.pop("pdf_export_method", None)
            self.readback.pop("pdf_export_save_as_error", None)
            self.readback.pop("hole_note_virtual_print_error", None)
            if saved_drawing:
                from .section_floor_dimension import read as read_section_floor_dimensions
                from .shaft_diameter_tolerance import read as read_shaft_diameter_tolerances
                from .tube_drawing import verify_saved as verify_tube_rows
                from .plate_pitch import registered_labels

                tube_notes = verify_tube_rows(self)
                if not expected_pitch_labels:
                    recovered_ordinates, bores = [], {}
                    expected_pitch_labels = registered_labels(self, ordinate_labels=recovered_ordinates, bore_checks=bores)
                    expected_ordinate_labels = expected_ordinate_labels or recovered_ordinates
                    if bores:
                        expected_pitch_labels.extend(bores["labels"])
                        expected_deviations = expected_deviations or bores["deviations"]
                        expected_hole_counts = expected_hole_counts or bores["counts"]
                saved_tube = self._saved_broken_tube_print_plan()
                if print_plan and any(view.get("broken_tube") for view in print_plan["views"]):
                    if saved_tube != print_plan:
                        raise OpFailed("Saved SolidWorks drawing lost its planned broken tube print geometry")
                else:
                    print_plan = saved_tube if saved_tube is not None else print_plan
                floors = read_section_floor_dimensions(self, expected=self.readback.get("section_floor_dimensions"))
                grooves = read_section_floor_dimensions(self, grooves=True)
                spans = read_section_floor_dimensions(self, projected=True)
                if expected := self.readback.get("edge_distances"):
                    if [(row["ref"], row["id"]) for row in spans] != [(row["ref"], row["id"]) for row in expected]:
                        raise OpFailed("Saved SolidWorks drawing lost its edge distance bindings")
                if expected := self.readback.get("groove_width_dimensions"):
                    if [(g["ref"], g["id"]) for g in grooves] != [(g["ref"], g["id"]) for g in expected]:
                        raise OpFailed("Saved SolidWorks drawing lost its groove width dimension bindings")
                shaft_diameters = read_shaft_diameter_tolerances(self)
                if self.readback.get("shaft_diameter_tolerances") and not shaft_diameters:
                    raise OpFailed("Saved SolidWorks drawing lost the numeric shaft diameter bindings")
                bore_depths = self.drawing_shaft_bore_depths()
                if planned_depths := self.readback.get("shaft_bore_depths"):
                    if [(row["ref"], row["id"]) for row in bore_depths] != [(row["ref"], row["id"]) for row in planned_depths]:
                        raise OpFailed("Saved SolidWorks drawing lost the shaft bore depth bindings")
                floor_finishes = self.drawing_pocket_floor_finishes()
                title_cells = self.drawing_title_treatment_cells()
                metadata_cells = self.drawing_title_metadata_cells()
                if identity := self.readback.get("plate_identity"):
                    from .plate_identity import check_title

                    check_title(metadata_cells, identity)
                if inspect_notes and self.readback.get("title_treatment_cells") and not title_cells:
                    raise OpFailed("Saved SolidWorks drawing lost its surface treatment bindings")
                if inspect_notes and (expected_metadata := self.readback.get("title_metadata_cells")):
                    saved_metadata = [{key: value for key, value in row.items() if key != "page"} for row in metadata_cells]
                    if expected_metadata != saved_metadata:
                        raise OpFailed("Saved SolidWorks drawing lost its title-block property bindings")
            else:
                floors, grooves, spans, floor_finishes = [], [], [], []
        flat_pattern = fmt == "dxf" and suffix == ".SLDPRT"
        if fmt == "step" or flat_pattern:
            active = self.sw.ActivateDoc3(self.model.GetTitle(), False, self.c.swDontRebuildActiveDoc, 0)
            if isinstance(active, tuple):  # makepy may include the out error code.
                active = active[0]
            if active is None or str(active.GetPathName()).casefold() != str(self.model.GetPathName()).casefold():
                raise OpFailed(f"could not activate {self.saved_path} for {fmt.upper()} export")
            self.model = active
            self.model.ClearSelection2(True)

        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".solidworks-export-", dir=destination.parent) as temp:
            output = Path(temp) / destination.name
            hole_checks = []
            if flat_pattern:
                from .sheet_metal import export_flat_pattern

                export_flat_pattern(self, output)
            else:
                err = self.model.SaveAs3(str(output), 0, self.c.swSaveAsOptions_Silent | self.c.swSaveAsOptions_Copy)
                if (fmt == "pdf" and err and not (err & ~PDF_SAVE_AS_PRINTER_ERRORS)
                        and (saved_drawing or (not suffix and self.model.GetType() == self.c.swDocDRAWING))):
                    output.unlink(missing_ok=True)
                    try:
                        self._print_drawing_pdf(output)
                    except (OpFailed, AttributeError, ImportError, OSError, ValueError,
                            getattr(self.pythoncom, "com_error", OSError)) as exc:
                        raise OpFailed(f"export pdf failed ({err}): {destination.name}; virtual print: {exc}") from exc
                    self.readback["pdf_export_save_as_error"] = err
                elif err != 0 or not output.is_file() or not output.stat().st_size:
                    raise OpFailed(f"export {fmt} failed ({err}): {destination.name}")
                if fmt == "pdf" and not has_pdf_signature(output):
                    raise OpFailed(f"export pdf returned an invalid file: {destination.name}")
                if fmt == "pdf" and saved_drawing:
                    def verify_print(path, notes):
                        # A virtual reprint has its own bytes. Bind each inspection
                        # to its input, before reading any printed hole labels.
                        nonlocal tube_digest
                        if tube_notes is not None:
                            with path.open("rb") as stream:
                                tube_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                        return verify_hole_note_print(path, notes)

                    hole_checks = self._checked_hole_notes(output, self.drawing_hole_notes(),
                                                           allow_fallback=err == 0, inspect_notes=inspect_notes,
                                                           verify=verify_print)
                    if reverse_counterbores:
                        from .hole_note_print import verify_reverse_counterbores

                        verify_reverse_counterbores(reverse_counterbores,
                                                    self.readback.get("reverse_counterbore_bindings", ()), hole_checks)
                    elif tube_notes:
                        from .hole_note_print import replay_tube_notes

                        replay_tube_notes(tube_notes, hole_checks)
            inspection = self._inspect_print_output(output, destination, print_plan) if print_plan is not None else None
            assembly_digest = (inspection["sha256"] if inspection and print_plan.get("assembly_source") else None)
            if bore_depths:
                try:
                    checks = verify_shaft_bore_depth_print(output, bore_depths)
                except ShaftBoreDepthPrintError:
                    raise
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed shaft bore depth print validation: {exc}") from exc
                if inspection is None:
                    with output.open("rb") as stream:
                        inspection = {"file": str(destination), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
                inspection["shaft_bore_depth_print_checks"] = checks
            if title_cells:
                try:
                    title_checks = verify_title_treatment_print(output, title_cells)
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed title-block surface treatment validation: {exc}") from exc
                if inspection is None:
                    with output.open("rb") as stream:
                        inspection = {"file": str(destination), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
                inspection["title_treatment_print_checks"] = title_checks
            if metadata_cells:
                try:
                    metadata_checks = verify_title_metadata_print(output, metadata_cells)
                    if identity:
                        check_title(metadata_checks, identity, printed=True)
                except TitleMetadataPrintError:
                    raise
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed title-block value validation: {exc}") from exc
                if inspection is None:
                    with output.open("rb") as stream:
                        inspection = {"file": str(destination), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
                inspection["title_metadata_print_checks"] = metadata_checks
            if expected_corners:
                from ...view_dimensions import verify_corner_notes
                from .view_dimensions import read_corner_notes

                try:
                    corners = verify_corner_notes(output, expected_corners, read_corner_notes(self))
                except (ValueError, OSError, TypeError, AttributeError, getattr(self.pythoncom, "com_error", OSError)) as exc:
                    raise OpFailed(f"{destination.name} failed corner callout validation: {exc}") from exc
            if fmt == "pdf" and inspect_notes and (hole_checks or floors or grooves or spans or floor_finishes
                                                   or shaft_diameters or expected_corners):
                if inspection is None:
                    with output.open("rb") as stream:
                        inspection = {"file": str(destination), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
                if hole_checks:
                    inspection["hole_note_print_checks"] = hole_checks
                if expected_corners:
                    inspection["corner_chamfer_checks"] = corners
                if floors:
                    inspection["section_floor_dimensions"] = floors
                if grooves:
                    inspection["groove_width_dimensions"] = grooves
                if spans:
                    inspection["edge_distances"] = spans
                if shaft_diameters:
                    inspection["shaft_diameter_tolerances"] = shaft_diameters
                if floor_finishes:
                    inspection["pocket_floor_finishes"] = floor_finishes
                    try:
                        inspection["pocket_floor_finish_print_checks"] = verify_pocket_floor_finish_print(output, floor_finishes)
                    except (OSError, ValueError) as exc:
                        raise OpFailed(f"{destination.name} failed pocket floor finish print validation: {exc}") from exc
            notes = self.drawing_technical_notes() if inspect_notes else ()
            if inspect_notes and (expected := self.readback.get("planned_face_notes")):
                verify_saved_face_notes(expected, [row for row in notes if row.get("role") == "face_note"])
            if notes:
                try:
                    note_checks = verify_technical_note_print(output, notes)
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed technical note print validation: {exc}") from exc
                if inspection is None:
                    with output.open("rb") as stream:
                        inspection = {"file": str(destination), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
                inspection["technical_note_print_checks"] = note_checks
            if print_plan and print_plan.get("designer") == "AI":
                from ...pdf_delivery import design_signature_evidence

                inspection["design_signature"] = design_signature_evidence(
                    output, inspection.get("title_metadata_print_checks", ()))
            if expected_notes:
                # Reject even a legible but stale block before replacing the prior PDF.
                from ...pdf_delivery import verify_planned_notes

                try:
                    verify_planned_notes(expected_notes, (inspection or {}).get("technical_note_print_checks", ()))
                except ValueError as exc:
                    raise OpFailed(str(exc)) from exc
            if expected_deviations:
                from ...learn.pdf_deviations import verify_printed_deviations

                if fmt != "pdf" or not saved_drawing:
                    raise OpFailed("numeric deviation checks require a saved drawing PDF")
                try:
                    with output.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    if inspection is None:
                        inspection = {"file": str(destination), "sha256": digest}
                    if inspection.get("sha256", digest) != digest:
                        raise ValueError("PDF changed during inspection")
                    inspection["deviation_print_checks"] = verify_printed_deviations(output, expected_deviations, digest)
                    if expected_hole_counts:
                        from .hole_dimensions import verify_printed_counts

                        inspection["printed_hole_counts"] = verify_printed_counts(
                            output, inspection["deviation_print_checks"], expected_hole_counts)
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed numeric deviation print validation: {exc}") from exc
            # Register both chains and the pitches in one pass. A repeated value,
            # including the two zero datums, needs a distinct printed object.
            dimension_labels = [*expected_pitch_labels, *expected_ordinate_labels]
            if dimension_labels:
                from .pitch_print import verify_print as verify_dimension_print

                kind = "hole dimension" if expected_ordinate_labels else "hole pitch"
                with output.open("rb") as stream:
                    dimension_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if inspection is None:
                    inspection = {"file": str(destination), "sha256": dimension_digest}
                if inspection.get("sha256", dimension_digest) != dimension_digest:
                    raise OpFailed(f"PDF changed before {kind} inspection")
                try:
                    checked = verify_dimension_print(output, dimension_labels, dimension_digest)
                except (OSError, ValueError) as exc:
                    raise OpFailed(f"{destination.name} failed {kind} print validation: {exc}") from exc
                if expected_pitch_labels:
                    rows = checked[:len(expected_pitch_labels)]
                    inspection["pitch_print_checks"] = [row for row in rows if not row.get("diameter")]
                    if diameters := [row for row in rows if row.get("diameter")]:
                        inspection["row_diameter_print_checks"] = diameters
                if expected_ordinate_labels:
                    inspection["ordinate_print_checks"] = checked[len(expected_pitch_labels):]
            region = self.readback.get("hole_table_region") if fmt == "pdf" else None
            if region:
                from .table_process_notes import check_print

                with output.open("rb") as stream:
                    table_digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if inspection is None:
                    inspection = {"file": str(destination), "sha256": table_digest}
                elif inspection.get("sha256", table_digest) != table_digest:
                    raise OpFailed("PDF changed before hole table inspection")
                report = check_print(output, self.readback["hole_table_rows"], **region, view_tags=view_tags)
                self.readback["hole_table_print"] = report
                if report["status"] == "mismatch":
                    raise OpFailed(f"Printed SolidWorks hole table mismatch at {report['failed_tags']}: "
                                   f"{report.get('failed_fields', {})}")
                if view_tags and (retry := self.readback.get("hole_tag_retry")):
                    from .hole_tag_retry import acceptable

                    if retry["status"] == "applied" and not acceptable(report, retry):
                        raise OpFailed("Saved PDF did not retain the hole label repair")
                    inspection["hole_tag_retry"] = retry
                inspection["hole_table_print"] = report
            # A file moved out of a private temp directory can keep its restrictive ACL on Windows.
            staged = tempfile.NamedTemporaryFile(prefix=f".{destination.name}.", dir=destination.parent, delete=False)
            publish = Path(staged.name)
            try:
                with staged, output.open("rb") as source:
                    shutil.copyfileobj(source, staged)
                if tube_notes is not None:
                    # Saving or printing can rebuild views or switch the referenced configuration.
                    verify_tube_rows(self)
                if assembly_digest:
                    from .assembly_drawing import verify_print_source

                    current = verify_print_source(self, print_plan["assembly_source"])
                    if current != inspection["assembly_configuration"]:
                        raise OpFailed("Assembly configuration changed after print inspection")
                if expected_deviations or dimension_labels or region or tube_notes is not None or print_plan:
                    with publish.open("rb") as stream:
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if assembly_digest and actual != assembly_digest:
                        raise OpFailed("PDF changed after assembly print inspection")
                    if tube_notes is not None and actual != tube_digest:
                        raise OpFailed("PDF changed during or after tube hole inspection")
                    if expected_deviations and actual != digest:
                        raise OpFailed("PDF changed after numeric deviation inspection")
                    if dimension_labels and actual != dimension_digest:
                        raise OpFailed(f"PDF changed after {kind} inspection")
                    if region and actual != table_digest:
                        raise OpFailed("PDF changed after hole table inspection")
                    if print_plan and actual != inspection["sha256"]:
                        raise OpFailed("PDF changed after drawing print inspection")
                publish.replace(destination)
            finally:
                publish.unlink(missing_ok=True)
        return inspection


def _short(v: Any, n: int = 300) -> Any:
    s = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(s) <= n else s[:n] + "…"
