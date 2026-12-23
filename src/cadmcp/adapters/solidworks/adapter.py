"""SolidWorks 适配器（Windows + pywin32）。

连接：用带版本号的 ProgID（SldWorks.Application.32 = 2024）并校验 RevisionNumber，
避免多版本共存时连到错误的 SolidWorks。建模/出图：执行 compile.py 生成的 NativeOp 计划。
已逐步通过 SolidWorks 2024 SP05 实机验证，完整验收范围见 docs/WINDOWS_TEST.md。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import sys
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from graphlib import TopologicalSorter
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp
from typing import Any

from ...annotation_refs import annotation_index, annotation_reference_report, compare_annotation_targets, precision_annotations
from ...drill_walls import drill_wall_plan, match_drill_walls
from ...slot_walls import match_slot_walls, slot_wall_plan
from ...assembly_quality import AssemblyPlacementControls, NativeOccurrence, PlacementDatumUpdate
from ...errors import (CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, DOC_NOT_FOUND, NATIVE_ERROR, REF_NOT_FOUND,
                       SPEC_INVALID, TARGET_BUSY, TARGET_UNAVAILABLE, CadError)
from ...ir.assembly_resolve import SourceInfo, euler_xyz
from ...ir.resolve import Box, ResolvedRef
from ...versioning import SW_PROGID, SW_REVISION, sw_version_from_file_history, sw_version_from_revision
from ..base import (CAPABILITIES, BuildResult, CadAdapter, DrawingReferenceReadback, PlateDependentSnapshot, PlateDrawingBaseline, ReboundFile,
                    export_verified_pdf, published_export_files, require_cold_export, verify_published_references)
from ..native import drawing_operation_failures
from .compile import compile_assembly, compile_model_drawing, compile_part

# 平台材料名 → SW 材料库（库名, 材料名）。按公司材料库调整。
DEFAULT_MATERIAL_MAP = {
    "Q235": ("SOLIDWORKS Materials", "AISI 1020"),
    "45#": ("SOLIDWORKS Materials", "AISI 1045 Steel, cold drawn"),
    "S45C": (str(Path(__file__).with_name("cadmcp-materials.sldmat")), "S45C"),
    "SUS304": ("SOLIDWORKS Materials", "AISI 304"),
    "AL6061": ("SOLIDWORKS Materials", "6061 Alloy"),
    "AL6061-T6": ("SOLIDWORKS Materials", "6061-T6 (SS)"),
    "AL6063-T5": ("SOLIDWORKS Materials", "6063-T5"),
    "AL7075-T6": ("SOLIDWORKS Materials", "7075-T6 (SN)"),
    "HDPE": ("SOLIDWORKS Materials", "PE High Density Film"),
    "SPCC": ("SOLIDWORKS Materials", "Plain Carbon Steel"),
    "40Cr": ("SOLIDWORKS Materials", "AISI 4140 Steel, normalized"),
}

REQUIRED_DRAWING_OPERATIONS = {
    "overall_dimension", "shaft_dimension", "leader_note", "section_cut", "broken_out_section", "section_view",
    "detail_view", "hole_tags", "retry_hole_tags", "hole_table", "datum_tag", "gtol", "surface_finish", "weld_symbol", "bom_balloons",
    "revision_table", "readback_annotations", "ordinate_dimensions", "rebuild_drawing_views", "through_hole_diameter",
    "record_plate_drawing", "angular_dimension", "tray_hole_diameter", "flat_hole_pitch", "model_edge_dimension",
    "general_surface_finish", "fit_gb_signatures", "shaft_centerline",
}
SW_API_TYPELIB = "{83A33D31-27C5-11CE-BFD4-00400513BB57}"


def _api_library(version: str):
    from win32com.client import gencache  # type: ignore[import-not-found]

    return gencache.EnsureModule(SW_API_TYPELIB, 0, SW_REVISION[version], 0, bForDemand=False)


def _wait_started(app, timeout=120.):
    """本程序启动的 SolidWorks：登记完接口时插件和界面可能还没加载完，这时新建文件会失败。读不到就不等。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if getattr(app, "StartupProcessCompleted", True) is not False:
                return
        except Exception:  # noqa: BLE001  加载期间会拒绝调用
            pass
        time.sleep(.5)
    logging.getLogger("cadmcp").warning("SolidWorks 启动 %.0f 秒后仍未报告加载完成，继续执行", timeout)


def _desktop_started(pid):
    """Read the OS creation time independently of the COM proxy."""
    import win32api
    import win32con
    import win32process

    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            return win32process.GetProcessTimes(handle)["CreationTime"].isoformat()
        finally:
            handle.Close()
    except Exception as exc:
        raise CadError(TARGET_BUSY, "cannot verify SolidWorks process creation time",
                       details=dict(pid=pid, stage="process_identity", winerror=getattr(exc, "winerror", None)),
                       hint="保留窗口，检查原进程是否仍在运行，以及 Windows 会话和访问权限。") from exc


def _bind_interface(library, name: str, obj):
    from win32com.client import gencache  # type: ignore[import-not-found]

    if obj is None:
        return None
    interface = gencache.GetClassForCLSID(str(library.NamesToIIDMap[name]))
    return interface(obj._oleobj_)


def _connect_application(version: str):
    from win32com.client import Dispatch, gencache  # type: ignore[import-not-found]

    app = Dispatch(SW_PROGID[version])
    try:
        return gencache.EnsureDispatch(app)
    except TypeError:
        # The running application may not expose the type information makepy asks for.
        # Use the registered API type library for the requested release in that case.
        return _bind_interface(_api_library(version), "ISldWorks", app)


class _DocumentDispatch:
    _RETURN_TYPES = {"GetCurrentSheet": "ISheet", "InsertNote": "INote",
                     "AddComponent5": "IComponent2"}

    def __init__(self, document, library, document_types):
        self._document = _bind_interface(library, "IModelDoc2", document)
        name = document_types.get(self._document.GetType())
        self._specific = _bind_interface(library, name, document) if name else document
        self._library = library

    def __getattr__(self, name):
        try:
            member = getattr(self._document, name)
        except AttributeError:
            member = getattr(self._specific, name)
        if name == "SelectionManager":
            return _bind_interface(self._library, "ISelectionMgr", member)
        if name == "GetCurrentSheet":
            return lambda: _SheetDispatch(self._library, member())
        if name in self._RETURN_TYPES:
            return lambda *args: _bind_interface(self._library, self._RETURN_TYPES[name], member(*args))
        if name in {"FirstFeature", "FeatureByName"}:
            return lambda *args: _bind_feature(self._library, member(*args))
        if name == "GetFirstView":
            return lambda: _bind_view(self._library, member())
        if name == "GetViews":
            return lambda: tuple(tuple(_bind_view(self._library, view) for view in sheet) for sheet in member() or ())
        if name in {"CreateDrawViewFromModelView3", "CreateFlatPatternViewFromModelView3", "CreateSectionViewAt5", "CreateDetailViewAt4"}:
            return lambda *args: _bind_view(self._library, member(*args))
        if name == "GetComponents":
            return lambda *args: tuple(_bind_interface(self._library, "IComponent2", item) for item in member(*args) or ())
        return member


def _bind_feature(library, feature):
    if feature is None:
        return None
    return _FeatureDispatch(library, feature)


class _FeatureDispatch:
    def __init__(self, library, feature):
        object.__setattr__(self, "_library", library)
        object.__setattr__(self, "_feature", _bind_interface(library, "IFeature", feature))

    def __getattr__(self, name):
        member = getattr(self._feature, name)
        if name in {"GetNextFeature", "GetFirstSubFeature", "GetNextSubFeature"}:
            return lambda: _bind_feature(self._library, member())
        return member

    def __setattr__(self, name, value):
        setattr(self._feature, name, value)


def _bind_view(library, view):
    return _ViewDispatch(library, view) if view is not None else None


class _ViewDispatch:
    def __init__(self, library, view):
        object.__setattr__(self, "_library", library)
        object.__setattr__(self, "_view", _bind_interface(library, "IView", view))

    def GetNextView(self):
        return _bind_view(self._library, self._view.GetNextView())

    def GetBaseView(self):
        # pywin32 can expose a no-argument accessor as its already resolved value.
        member = self._view.GetBaseView
        base = member() if callable(member) and not hasattr(member, "_oleobj_") else member
        return _bind_view(self._library, base)

    def GetDisplayDimensions(self):
        # SW 2024's array omits the zero ordinate; the linked iterator includes it.
        dimensions = []
        current = self._view.GetFirstDisplayDimension5()
        while current is not None:
            display = _AnnotatedDispatch(self._library, "IDisplayDimension", current)
            dimensions.append(display)
            current = display.GetNext5()
        return tuple(dimensions)

    def GetFirstNote(self):
        note = self._view.GetFirstNote()
        return _AnnotatedDispatch(self._library, "INote", note) if note is not None else None

    def GetAnnotations(self):
        return tuple(_bind_interface(self._library, "IAnnotation", item) for item in self._view.GetAnnotations() or ())

    def GetTableAnnotations(self):
        return tuple(_TableDispatch(self._library, item) for item in self._view.GetTableAnnotations() or ())

    def __getattr__(self, name):
        return getattr(self._view, name)

    def __setattr__(self, name, value):
        setattr(self._view, name, value)


class _SheetDispatch:
    def __init__(self, library, sheet):
        object.__setattr__(self, "_sheet", _bind_interface(library, "ISheet", sheet))

    def GetSize(self, width=0., height=0.):
        # These are in/out doubles in SW's type library, not optional outputs.
        return self._sheet.GetSize(float(width), float(height))

    def __getattr__(self, name):
        return getattr(self._sheet, name)

    def __setattr__(self, name, value):
        setattr(self._sheet, name, value)


class _TableDispatch:
    def __init__(self, library, table):
        object.__setattr__(self, "_library", library)
        object.__setattr__(self, "_table", _bind_interface(library, "ITableAnnotation", table))

    def GetAnnotation(self):
        return _bind_interface(self._library, "IAnnotation", self._table.GetAnnotation())

    def __getattr__(self, name):
        return getattr(self._table, name)

    def __setattr__(self, name, value):
        setattr(self._table, name, value)


class _AnnotatedDispatch:
    def __init__(self, library, name, value):
        object.__setattr__(self, "_library", library)
        object.__setattr__(self, "_value", _bind_interface(library, name, value))

    def GetAnnotation(self):
        return _bind_interface(self._library, "IAnnotation", self._value.GetAnnotation())

    def GetNext(self):
        note = self._value.GetNext()
        return _AnnotatedDispatch(self._library, "INote", note) if note is not None else None

    def __getattr__(self, name):
        return getattr(self._value, name)

    def __setattr__(self, name, value):
        setattr(self._value, name, value)


class _GtolDispatch(_AnnotatedDispatch):
    def __init__(self, library, value):
        super().__init__(library, "IGtol", value)

    def GetFrame(self, index):
        return _bind_interface(self._library, "IGtolFrame", self._value.GetFrame(index))


class _MathUtilityDispatch:
    def __init__(self, library, obj):
        self._library = library
        self._utility = _bind_interface(library, "IMathUtility", obj)

    @staticmethod
    def _double_array(values):
        import pythoncom
        from win32com.client import VARIANT

        return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, values)

    def CreatePoint(self, coordinates):
        return _bind_interface(self._library, "IMathPoint", self._utility.CreatePoint(self._double_array(coordinates)))

    def CreateTransform(self, matrix):
        return _bind_interface(self._library, "IMathTransform", self._utility.CreateTransform(self._double_array(matrix)))

    def __getattr__(self, name):
        return getattr(self._utility, name)


class _ApplicationDispatch:
    _DOCUMENT_METHODS = {"NewDocument", "OpenDoc6", "ActivateDoc3", "GetOpenDocumentByName"}

    def __init__(self, app, library, constants):
        self._app = app
        self._library = library
        self.own_files = set()  # 本程序打开、激活或保存过的文件；其余可见窗口是用户自己打开的
        self._document_types = {constants.swDocPART: "IPartDoc", constants.swDocASSEMBLY: "IAssemblyDoc",
                                constants.swDocDRAWING: "IDrawingDoc"}

    def bind_interface(self, name, value):
        if value is None:
            return None
        if name in {"IModelDoc2", "IPartDoc", "IAssemblyDoc", "IDrawingDoc"}:
            return self._bind_document(value)
        if name == "IView":
            return _bind_view(self._library, value)
        if name == "IDisplayDimension":
            return _AnnotatedDispatch(self._library, name, value)
        if name == "IGtol":
            return _GtolDispatch(self._library, value)
        if name == "ITableAnnotation":
            return _TableDispatch(self._library, value)
        return _bind_interface(self._library, name, value)

    def supports_interface(self, name, value):
        import pythoncom

        try:
            iid = self._library.NamesToIIDMap[name]
            return value._oleobj_.QueryInterface(iid, pythoncom.IID_IDispatch) is not None
        except (AttributeError, KeyError, TypeError, pythoncom.com_error):
            return False

    def __getattr__(self, name):
        member = getattr(self._app, name)
        if name == "GetMathUtility":
            return lambda: _MathUtilityDispatch(self._library, member())
        if name == "GetDocuments":
            return lambda: tuple(self._bind_document(doc) for doc in member() or ())
        if name not in self._DOCUMENT_METHODS:
            return member

        @wraps(member)
        def document_result(*args, **kwargs):
            if name == "OpenDoc6":
                self.own_file(args[0])
            result = member(*args, **kwargs)
            if name == "ActivateDoc3":  # 激活会让随装配载入的零件变成可见窗口
                active = result[0] if isinstance(result, tuple) else result
                if active is not None and (path := self._bind_document(active).GetPathName()):
                    self.own_file(path)
            if isinstance(result, tuple):  # Keep out parameters from OpenDoc6 and ActivateDoc3.
                document, *status = result
                return (self._bind_document(document), *status)
            return self._bind_document(result)

        return document_result

    def own_file(self, path):
        self.own_files.add(str(Path(path).resolve()).casefold())

    def _bind_document(self, document):
        if document is None:
            return None
        return _DocumentDispatch(document, self._library, self._document_types)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


@contextmanager
def saved_part_measurements(adapter, check_host):
    """Require cold, single-body measurements in this locked checked build only."""
    if getattr(adapter, "_saved_part_guard", None) is not None:
        raise CadError(TARGET_BUSY, "another saved part measurement is active")
    adapter._saved_part_guard = check_host
    try:
        yield
    finally:
        del adapter._saved_part_guard


def _saved_part_measurements(adapter, path, spec, digest):
    from .executor import MM
    from .plate import _exact_box

    adapter._saved_part_guard()
    if (not getattr(adapter, "_project_pid", None) or path.is_symlink() or _digest(path) != digest
            or adapter.sw.GetOpenDocumentByName(str(path)) is not None):
        raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: expected an unloaded, unchanged saved part")
    with adapter._native_document(path, close_after=True, readonly=True) as saved:
        doc = saved.model
        if (not doc.IsOpenedReadOnly() or doc.GetSaveFlag() or Path(doc.GetPathName()).resolve() != path.resolve()
                or doc.GetCustomInfoValue("", "PartNo") != spec.part_no):
            raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: saved part identity mismatch")
        # Read mass before any geometry query. GetPartBox is approximate and
        # cannot support sub-millimetre acceptance limits on a curved profile.
        if spec.material_density_kg_m3 is None:
            saved.op_measure_mass(mapped_grade=spec.material)
        else:
            # Explicit density uses the named, generated material catalogue.
            # A site alias applies only to ordinary library grades.
            saved.op_measure_mass(expect_density_kg_m3=spec.material_density_kg_m3, expect_material=spec.material)
        bodies = saved._qi(doc, "PartDoc").GetBodies2(saved._k("swSolidBody", 0), False) or ()
        if len(bodies) != 1:
            raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: expected exactly one saved solid")
        bounds = [v / MM for v in _exact_box(saved, bodies[0])]
        sizes = [bounds[i+3] - bounds[i] for i in range(3)]
        if doc.GetSaveFlag() or not all(math.isfinite(v) and v > 0 for v in sizes):
            raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: dirty part or invalid saved solid bounds")
        measured = dict(saved.readback, bbox_mm=sizes, saved_part_sha256=digest.hex(),
                        bbox_bounds_mm=[bounds[i] for i in (0, 3, 1, 4, 2, 5)])
        del bodies, doc
    adapter._saved_part_guard()
    if path.is_symlink() or _digest(path) != digest:
        raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: saved part changed during readback")
    return measured


class _TrialBuild:
    """Process-local identity shared by the deep copies of one verified build."""

    __slots__ = ("__weakref__",)

    def __deepcopy__(self, memo):
        return self


def _socket_trial_instances(model):
    if getattr(model, "properties", {}).get("CADMCP_SocketTrial") != "1":
        return []
    return [i for i in model.instances if i.source.source.startswith("file:TRIAL_SC_")]


def _check_socket_files(expected):
    for filename, digest in expected.items():
        file = Path(filename)
        try:
            if file.is_symlink() or _digest(file).hex() != digest:
                raise CadError(CHECKS_NOT_PASSED, f"{file.name}: socket trial file changed")
        except OSError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{file.name}: cannot verify socket trial file") from exc


@dataclass(frozen=True)
class _SolidWorksPlateBaseline(PlateDrawingBaseline):
    digest: bytes
    recipe: dict[str, Any]
    tag_positions: dict[str, tuple[float, ...]] | None


@dataclass
class _PartReview:
    pid: int
    drawing: Path
    part: Path
    document: Any

    def checked(self, adapter, drawing, references):
        ex = self.document
        if (ex is None or self.drawing != drawing or references != {self.part}
                or adapter._project_pid != self.pid or adapter.sw._app.GetProcessID() != self.pid
                or Path(ex.model.GetPathName()).resolve() != drawing):
            raise CadError(NATIVE_ERROR, "SolidWorks part review identity changed")
        return ex


def _native_coordinate_ref(name, definition):
    """SW coordinate feature axes and origin are expressed in the owning model."""
    from .executor import MM, _coordinate_data

    data = _coordinate_data(name, definition)
    rotation = [[data[j*3+i] for j in range(3)] for i in range(3)]
    return ResolvedRef(name, "csys", tuple(x/MM for x in data[9:12]), euler_xyz(rotation))


class SolidWorksAdapter(CadAdapter):
    cad = "solidworks"
    supports_release_revision = True
    delivers_drawing_pdf = True
    tracks_external_references = True
    verifies_native_edit_interference = True
    supports_general_surface_finish = True
    tracks_native_specs = True
    supports_source_reference_map = True
    supports_balloon_view = True
    recycle_memory_mb = 0  # 构造时按节点配置覆盖
    recycle_every = 0
    memory_hard_limit_mb = 0
    guard_native_builds = True
    memory_reserve_mb = 4096
    _memory_budget = None
    _memory_recycles = 0
    _builds = 0

    def __init__(self, version: str, visible: bool = True, templates: dict[str, str] | None = None,
                 material_map: dict[str, list[str]] | None = None, library_root: str = "",
                 holes_via: str = "cut", view_map: dict[str, list] | None = None,
                 recycle_memory_mb: int = 6000, recycle_every: int = 40,
                 memory_hard_limit_mb: int = 0, memory_reserve_mb: int = 4096, *, recovery_host=None):
        if sys.platform != "win32":
            raise CadError(TARGET_UNAVAILABLE, "SolidWorks adapter requires Windows", hint="在 macOS/Linux 上使用 mock 目标")
        from .executor import OpFailed, load_constants
        from .memory import StandaloneMemory

        self.standalone_memory = StandaloneMemory()
        self.version = version
        self.ext = {"part": ".SLDPRT", "assembly": ".SLDASM", "drawing": ".SLDDRW"}
        self.visible = visible
        if type(memory_hard_limit_mb) is not int or memory_hard_limit_mb < 0:
            raise CadError(SPEC_INVALID, "memory_hard_limit_mb must be a non-negative integer")
        if memory_hard_limit_mb and (visible or type(memory_reserve_mb) is not int or memory_reserve_mb <= 0
                                     or not 0 <= recycle_memory_mb < memory_hard_limit_mb):
            raise CadError(SPEC_INVALID, "A capped SolidWorks worker requires visible=false, a positive reserve and a lower recycle threshold")
        # Recycling is restricted to an owned, capped worker outside a pinned project.
        self.recycle_memory_mb = recycle_memory_mb
        self.recycle_every = recycle_every
        self.memory_hard_limit_mb = memory_hard_limit_mb
        self.memory_reserve_mb = memory_reserve_mb
        try:
            self.constants = load_constants()
        except ImportError as e:  # 只让这个目标不可用，不拖垮整个服务
            raise CadError(TARGET_UNAVAILABLE, f"SolidWorks 连接组件缺失：{e}",
                           hint="安装 pywin32（uv sync --extra windows），或使用安装版") from e
        except OpFailed as e:
            raise CadError(TARGET_UNAVAILABLE, f"没有找到 SolidWorks 类型库：{e}", hint="确认本机已安装并启动过 SolidWorks") from e
        if recovery_host is None:
            self._connect()
        else:
            self._attach_project_host(recovery_host)
        self.templates = templates or {}
        self.material_map = {k: tuple(v) for k, v in (material_map or {}).items()} or DEFAULT_MATERIAL_MAP
        self.library_root = library_root
        self.holes_via = holes_via
        if view_map:
            from . import compile as c
            c.SW_VIEW.update({k: tuple(v) for k, v in view_map.items()})

    def project_host_identity(self):
        return self._host_identity(self.sw._app, require_idle=True)

    def project_connection_identity(self):
        if self.memory_hard_limit_mb:
            return None
        return self._host_identity(self.sw._app, require_idle=False)

    def _host_identity(self, app, *, require_idle):
        pid = int(app.GetProcessID())
        if self.memory_hard_limit_mb or (require_idle and (app.GetDocumentCount() or app.CommandInProgress)):
            raise CadError(TARGET_BUSY, "project recovery requires an idle desktop SolidWorks process")
        started = _desktop_started(pid)
        return dict(pid=pid, started=started, revision=str(app.RevisionNumber()))

    def _attach_project_host(self, expected):
        from .parallel import _existing_desktop, _read_desktop
        from .memory import cad_processes

        pid = expected["pid"]
        if self.memory_hard_limit_mb or cad_processes() != {pid: "sldworks.exe"}:
            raise CadError(TARGET_BUSY, "original desktop SolidWorks process required")
        raw, route = _existing_desktop(pid, SW_PROGID[self.version])
        library = _api_library(self.version)

        def identify():
            app = _bind_interface(library, "ISldWorks", raw)
            return app, self._host_identity(app, require_idle=True)

        try:
            app, identity = _read_desktop(pid, "recovery_identity", identify)
        except CadError as exc:
            from .connection import disconnected_hresult

            if (exc.details or {}).get("stage") != "recovery_identity" or disconnected_hresult(exc) is None:
                raise
            if cad_processes() != {pid: "sldworks.exe"} or _desktop_started(pid) != expected["started"]:
                raise CadError(TARGET_BUSY, "SolidWorks project host identity changed") from exc
            # Never retry on a disconnected proxy. Only reacquire the same idle
            # host, before installing it or issuing any document operation.
            raw, route = _existing_desktop(pid, SW_PROGID[self.version])
            app, identity = _read_desktop(pid, "recovery_identity", identify)
        if (sw_version_from_revision(identity["revision"]) != self.version or identity != expected
                or cad_processes() != {pid: "sldworks.exe"}):
            raise CadError(TARGET_BUSY, "SolidWorks project host identity changed")
        self.sw = _ApplicationDispatch(app, library, self.constants)
        self.revision = identity["revision"]
        self._desktop_binding = dict(pid=pid, route=route, recovery=True)
        self._builds = 0

    def reconnect_after_save(self, expected):
        """Probe only the application at a verified boundary. Never repeat a writer call."""
        from .connection import disconnected_hresult
        from .parallel import _read_desktop

        if self.memory_hard_limit_mb or self._project_pid != expected["pid"]:
            raise CadError(TARGET_BUSY, "original pinned desktop required")
        try:
            pid = _read_desktop(expected["pid"], "saved_probe", lambda: self.sw._app.GetProcessID())
        except Exception as exc:
            code = disconnected_hresult(exc)
            if code is None:
                raise
        else:
            if pid != expected["pid"] or _desktop_started(pid) != expected["started"]:
                raise CadError(TARGET_BUSY, "SolidWorks project host changed")
            return None
        self._attach_project_host(expected)
        return code

    def _connect(self) -> None:
        from .memory import MemoryBudget, cad_processes, require_headroom

        progid = SW_PROGID[self.version]
        if self.memory_hard_limit_mb:
            require_headroom(self.memory_hard_limit_mb + self.memory_reserve_mb)
            if cad_processes():
                raise CadError(TARGET_UNAVAILABLE, "A desktop CAD process is already running; the capped worker needs its own instance",
                               details={"resource": "memory"})
        existing = [] if self.memory_hard_limit_mb else [
            pid for pid, image in cad_processes().items() if image == "sldworks.exe"]
        if len(existing) > 1:
            raise CadError(TARGET_BUSY, "multiple SolidWorks desktops; cannot select a single project host")
        launched = started = None
        try:
            if existing or self.visible:
                from .parallel import _desktop_executable, _existing_desktop, _new_server, _read_desktop

                from .connection import disconnected_hresult

                started = _desktop_started(existing[0]) if existing else None
                library = _api_library(self.version)
                if not existing:
                    # A newly launched process must publish its own PID moniker.
                    launched, raw = _new_server(_desktop_executable(progid), 120, single=True)
                    route = "launched_pid_rot"

                def identify():
                    bound = _bind_interface(library, "ISldWorks", raw)
                    return bound, str(bound.RevisionNumber()), int(bound.GetProcessID())

                selected = existing[0] if existing else launched.pid
                for attempt in range(2):
                    if existing:
                        raw, route = _existing_desktop(selected, progid)
                    try:
                        app, rev, pid = _read_desktop(selected, "desktop_identity", identify)
                        break
                    except Exception as exc:
                        # Only the initial read-only handshake can discard a stale registration.
                        lost = disconnected_hresult(exc)
                        if lost is None or not existing:
                            raise
                        if (attempt or [p for p, image in cad_processes().items() if image == "sldworks.exe"]
                                != [selected] or _desktop_started(selected) != started):
                            raise CadError(TARGET_BUSY, "SolidWorks desktop lost during initial handshake",
                                           details=dict(pid=selected, stage="desktop_identity", hresult=lost,
                                                        attempts=attempt+1),
                                           hint="保留原窗口，待接口就绪后再连接。") from exc
                        del raw
            else:
                app = _connect_application(self.version)
                rev = str(app.RevisionNumber())
                pid = int(app.GetProcessID())
        except CadError as exc:
            # Pin the process observed BEFORE the lookup. A PID from the timeout
            # alone is insufficient to retry a worker in a long-lived gateway.
            details = exc.details or {}
            if (details.get("stage") == "rot_lookup"
                    or (details.get("stage") == "desktop_identity" and "timeout_s" in details)):
                if existing and started and details.get("pid") == existing[0]:
                    details["started"] = started
                elif launched is not None:
                    from .parallel import _remember_launch

                    _remember_launch(launched, exc)
            raise
        except Exception as e:  # noqa: BLE001
            if existing:
                raise CadError(TARGET_UNAVAILABLE, f"cannot attach to running {progid}",
                               details=dict(pid=existing[0], stage="desktop_attach", error=type(e).__name__,
                                            hresult=getattr(e, "hresult", None)),
                               hint="保留 SW 窗口，核对当前会话权限与版本接口注册。") from e
            raise CadError(TARGET_UNAVAILABLE, f"cannot start {progid}: {e}", hint="确认 SolidWorks 已安装并授权") from None
        actual = sw_version_from_revision(rev)
        if actual != self.version:
            raise CadError(TARGET_UNAVAILABLE, f"{progid} connected to SolidWorks {actual} (rev {rev}), expected {self.version}",
                           hint="检查 COM 注册；建议一台机器只装一个 SW 大版本")
        dispatch = _ApplicationDispatch(app, _api_library(self.version), self.constants)
        if self.memory_hard_limit_mb:
            if app.UserControl or app.GetDocumentCount() or cad_processes() != {pid: "sldworks.exe"}:
                raise CadError(TARGET_UNAVAILABLE, "Could not verify exclusive ownership of the new SolidWorks process")
            try:
                self._memory_budget = MemoryBudget(pid, self.memory_hard_limit_mb, self.memory_reserve_mb)
                app.UserControlBackground = True
                app.Visible = False
            except Exception as exc:
                if self._memory_budget is not None:
                    self._memory_budget.stop()
                    self._memory_budget = None
                raise CadError(TARGET_UNAVAILABLE, f"Could not enforce the SolidWorks memory budget: {exc}",
                               details={"resource": "memory", "pid": pid}) from exc
        else:
            current = [p for p, image in cad_processes().items() if image == "sldworks.exe"]
            if (current != [pid] or (existing and (existing != current or _desktop_started(pid) != started))
                    or (launched is not None and (launched.pid != pid or launched.poll() is not None))):
                raise CadError(TARGET_BUSY, "SolidWorks desktop changed during connection")
            if not existing:
                app.Visible = self.visible
                _wait_started(app)
        self._desktop_binding = dict(pid=pid, route=route, recovery=False) if existing or self.visible else None
        self.revision = rev
        self.sw = dispatch
        self._builds = 0

    def _process_memory_mb(self) -> float | None:
        """SolidWorks 进程的提交内存（PagefileUsage，MB）；读不到返回 None。"""
        if self._memory_budget is not None:
            return self._memory_budget.committed_mb()
        try:
            import win32api  # type: ignore[import-not-found]
            import win32con  # type: ignore[import-not-found]
            import win32process  # type: ignore[import-not-found]

            handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False,
                                          int(self.sw.GetProcessID()))
            try:
                return win32process.GetProcessMemoryInfo(handle)["PagefileUsage"] / 2**20
            finally:
                win32api.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None

    def memory_status(self) -> dict[str, Any]:
        from .memory import available_memory_mb

        budget = self._memory_budget
        if budget is None:
            return {}
        available = available_memory_mb()
        details = {"pid": budget.pid, "hard_limit_mb": budget.limit_mb, "reserve_mb": budget.reserve_mb,
                   "recycles": self._memory_recycles, **available}
        if budget.trip is not None or not budget.running():
            raise CadError(TARGET_UNAVAILABLE, "The dedicated SolidWorks process stopped during the batch",
                           details={"resource": "memory", **details, "last_pressure": budget.trip})
        return {**details, "committed_mb": round(budget.committed_mb(), 1)}

    @contextmanager
    def single_project(self):
        """Pin a batch to this connection. Never restart the host between related documents."""
        if self.sw is None or getattr(self, "_project_pid", None) is not None:
            raise CadError(TARGET_BUSY, "a connected idle SolidWorks target is required")
        app = self.sw._app
        pid = int(app.GetProcessID())
        self._project_pid = pid
        try:
            yield pid
            if self.sw is None or self.sw._app.GetProcessID() != pid:
                raise CadError(TARGET_BUSY, "SolidWorks project host changed")
        finally:
            self._project_pid = None

    def project_memory(self, pid):
        from .memory import ProjectMemory

        if not pid or self._project_pid != pid:
            raise CadError(TARGET_BUSY, "memory sampling requires a pinned SolidWorks project")
        return self._sample_project(ProjectMemory(pid))

    @contextmanager
    def _sample_project(self, sampler):
        with sampler:
            self._project_sampler = sampler
            try:
                yield sampler
            finally:
                self._project_sampler = None

    def project_client_memory(self):
        from .memory import client_memory_snapshot

        sample = client_memory_snapshot()
        sampler = getattr(self, "_project_sampler", None)
        if sample and sampler is not None:
            sample.update(sampler.host_resources())
        return sample

    def project_pressure_sample(self, pid):
        """Sample the pinned process handle only, without opening or querying a document."""
        sampler = getattr(self, "_project_sampler", None)
        if sampler is None or self._project_pid != pid or sampler.pid != pid:
            return None
        sample = self.project_client_memory()
        if not sample:
            return None
        host = sampler.current_mb()
        return dict(sample, solidworks_mb=host,
                    other_commit_mb=sample["system_commit_mb"] - host - sample["client_mb"])

    def release_project_references(self, pid):
        """Drop unreachable client wrappers on the owning COM thread. Never close a user document."""
        import gc

        self.wait_project_memory(pid, 0)
        gc.collect()
        self.wait_project_memory(pid, 0)

    def _observe_project_memory(self):
        if (sampler := getattr(self, "_project_sampler", None)) is not None:
            sampler.observe()

    def wait_project_memory(self, pid, seconds):
        """Stay attached and service COM messages without opening another document."""
        import time
        import pythoncom

        deadline = time.monotonic() + seconds
        while True:
            pythoncom.PumpWaitingMessages()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(.1, remaining))
        if self._project_pid != pid or self.sw is None or self.sw._app.GetProcessID() != pid:
            raise CadError(TARGET_BUSY, "SolidWorks project host changed while waiting for memory")

    def _recycle_if_needed(self) -> None:
        """Recycle only an owned capped worker between projects, never a desktop."""
        if getattr(self, "_project_pid", None) is not None:
            if self.sw is None or self.sw._app.GetProcessID() != self._project_pid:
                raise CadError(TARGET_BUSY, "SolidWorks project host changed")
            if guard := getattr(self, "_saved_part_guard", None):
                guard()
            return
        if not self.memory_hard_limit_mb:
            return
        if self.sw is None:
            self._connect()
        status = self.memory_status()
        pressure = bool(status and min(status["available_ram_mb"], status["available_commit_mb"]) < self.memory_reserve_mb)
        if not (self.recycle_memory_mb or self.recycle_every or pressure):
            return
        if self.sw.GetDocumentCount():
            if pressure:
                raise CadError(TARGET_BUSY, "Windows memory reserve reached with documents open",
                               details={"resource": "memory", **status})
            return
        memory = status.get("committed_mb")
        if not status and self.recycle_memory_mb:
            memory = self._process_memory_mb()
        if not (pressure or (self.recycle_memory_mb and memory is not None and memory >= self.recycle_memory_mb)
                or (self.recycle_every and self._builds >= self.recycle_every)):
            return
        self._restart()

    def exit_idle_after_pressure(self, expected, pressure, *, authorized=False):
        """Explicitly authorized desktop exit after a saved project has paused. Never force or relaunch."""
        pid = expected["pid"]
        required = pressure.get("required_available_mb")
        cleanup = pressure.get("pinned_cleanup") or {}
        samples = [cleanup.get(stage) for stage in ("before", "after_release", "after_wait")]
        if (authorized is not True or pressure.get("resource") != "memory"
                or pressure.get("system_memory_sufficient") is not False
                or type(required) is not int or required <= 0 or cleanup.get("pid") != pid
                or not all(isinstance(row, dict) and type(row.get("solidworks_mb")) is int
                           and row["solidworks_mb"] > 0 and type(row.get("client_pid")) is int
                           and row["client_pid"] > 0 for row in samples)
                or len({row["client_pid"] for row in samples}) != 1):
            raise CadError(TARGET_BUSY, "requires a paused, unpinned desktop with failed memory recovery")
        # System pressure can persist even when SW released memory (e.g. another app grew).
        baseline = samples[0]["solidworks_mb"]
        if samples[-1]["solidworks_mb"] < baseline:
            return dict(exited=False, reason="solidworks_memory_reduced")

        return self._exit_idle_desktop(expected, lambda _, process: process.sample() >= baseline,
                                       required_mb=required, retained_mb=baseline)

    def _exit_idle_desktop(self, expected, still_needed, *, required_mb, retained_mb):
        from .memory import ProcessMemory, available_memory_mb, cad_processes

        pid = expected["pid"]
        if (self.sw is None or getattr(self, "_project_pid", None) is not None
                or getattr(self, "_project_sampler", None) is not None or self.memory_hard_limit_mb
                or cad_processes() != {pid: "sldworks.exe"}):
            raise CadError(TARGET_BUSY, "requires a single unpinned desktop")
        process = ProcessMemory(pid)
        try:
            app = self.sw._app
            if self._host_identity(app, require_idle=True) != expected or cad_processes() != {pid: "sldworks.exe"}:
                raise CadError(TARGET_BUSY, "SolidWorks desktop changed before exit")
            def under_pressure(status):
                values = [status.get(key) for key in ("available_ram_mb", "available_commit_mb")]
                if (type(required_mb) is not int or required_mb <= 0
                        or type(retained_mb) is not int or retained_mb <= 0
                        or any(type(value) is not int or value < 0 for value in values)):
                    raise CadError(TARGET_BUSY, "cannot verify memory pressure before exit")
                return min(values) < required_mb

            before = available_memory_mb()
            if not under_pressure(before) or not still_needed(before, process):
                return dict(exited=False, reason="memory_recovered", before=before)
            committed = process.sample()
            if (not committed or process.exited(0) or self._host_identity(app, require_idle=True) != expected
                    or cad_processes() != {pid: "sldworks.exe"} or app.GetDocumentCount() != 0 or app.CommandInProgress):
                raise CadError(TARGET_BUSY, "SolidWorks no longer idle")
            # Delivery checks can include a long wait and file hashing. Recheck both budgets.
            current = available_memory_mb()
            if not under_pressure(current) or process.sample() < retained_mb:
                return dict(exited=False, reason="memory_recovered", before=before, current=current)
            if app.GetDocumentCount() or app.CommandInProgress:
                raise CadError(TARGET_BUSY, "SolidWorks no longer idle")
            try:
                app.ExitApp()
            except Exception:
                # A disconnected proxy is not proof of exit. Verify the original process handle.
                if not process.exited(30_000):
                    raise
            else:
                if not process.exited(30_000):
                    raise CadError(TARGET_BUSY, "SolidWorks did not exit normally, do not force or relaunch")
            self.sw = None
            self._desktop_binding = None
            return dict(exited=True, pid=pid, committed_mb=committed, before=before, after=available_memory_mb())
        finally:
            process.close()

    def _restart(self) -> None:
        budget = self._memory_budget
        if budget is None or getattr(self, "_project_pid", None) is not None:
            raise CadError(TARGET_BUSY, "cannot restart desktop or pinned SolidWorks")
        if int(self.sw.GetProcessID()) != budget.pid or self.sw.GetDocumentCount() or self.sw.CommandInProgress:
            raise CadError(TARGET_BUSY, "cannot recycle an unverified or busy SolidWorks worker")
        # Keep the cap active until the owned worker actually exits.
        try:
            self.sw.ExitApp()
        except Exception:  # noqa: BLE001  COM can disconnect during a successful exit.
            pass
        if not budget.wait_for_exit(15_000):
            raise CadError(TARGET_UNAVAILABLE, "The dedicated SolidWorks process did not exit normally")
        self._memory_budget = None
        self.sw = None
        budget.stop()
        self._memory_recycles += 1
        self._connect()

    def release(self) -> None:
        """停止服务时在创建线程上交还 COM 引用。只放引用，不退出 SolidWorks（可能是用户自己打开的）。"""
        self.sw = None

    def info(self) -> dict[str, Any]:
        data = {"cad": "solidworks", "version": self.version, "revision": self.revision, "adapter": "com"}
        if binding := getattr(self, "_desktop_binding", None):
            data["desktop_binding"] = binding.copy()
        return data

    def has_library_item(self, code: str) -> bool:
        return bool(self.library_root) and (Path(self.library_root) / f"{code}.SLDPRT").exists()

    def capabilities(self) -> dict[str, str]:
        caps = {c: "partial" for c in CAPABILITIES}  # 由契约测试结果覆盖
        caps.update({"set_parameters_existing": "partial", "replace_component": "none", "drawing.face_notes": "partial",
                     "drawing.centered_slot_grid": "partial", "part.shaft.end_tapers": "partial",
                     "revise_plate_holes": "partial" if self.holes_via == "cut" else "none", "bom.native": "partial",
                     "build_assembly.mounting_sites": "partial",
                     "build_assembly.insert_sites": "partial",
                     "drawing.overall_plus_minus": "partial",
                     "drawing.overall_deviations": "partial",
                     "build_assembly.workspace_part": "partial", "build_assembly.workspace_subassembly": "partial"})
        return caps

    def _executor(self):
        from .executor import SwExecutor
        return SwExecutor(self.sw, self.constants, self.material_map, self.templates)

    def _run(self, ops, out_dir: Path, name: str) -> tuple[Any, dict[str, Any]]:
        ex = self._executor()
        if getattr(self, "_project_pid", None) is not None:
            ex.require_material = True
        res = ex.run(ops, out_dir, name)
        failed = [r for r in res["log"] if not r["ok"]]
        regen = {"status": res["status"],
                 "errors": [f"{r['op']}: {r['error']}" for r in failed if res["status"] == "errors" and r is failed[-1]],
                 "warnings": [f"{r['op']}: {r['error']}" for r in failed if not (res["status"] == "errors" and r is failed[-1])],
                 "oplog": str(out_dir / f"{name}.oplog.json")}
        if res["status"] == "errors" or ex.saved_path is None:
            diagnostics = failed[-1]["error"] if failed else None
            if ex.model is not None:
                try:
                    ex.op_close_document()
                except Exception as exc:  # noqa: BLE001
                    diagnostics = f"{diagnostics or 'Build error'}. Closing the failed build also failed: {exc}"
            raise CadError(NATIVE_ERROR, f"SolidWorks build of {name} failed at op {failed[-1]['op'] if failed else '?'}",
                           hint=f"查看 {regen['oplog']}；把该文件发回开发组",
                           native_code=diagnostics)
        if ex.saved_path.suffix.lower() in (".slddrw", ".sldasm"):
            # The surrounding document scope unloads these by path. Hand back
            # only the evidence before that scope starts closing dependencies.
            from .executor import release_document_references

            release_document_references(ex)
        return ex, regen

    def file_version(self, path: Path) -> tuple[str, str] | None:
        hist = self.sw.VersionHistory(str(path))
        if not hist:
            return None
        year = sw_version_from_file_history(str(hist[-1]))
        return ("solidworks", year) if year else None

    def build_part(self, spec, resolved, out_dir: Path) -> BuildResult:
        from .executor import close_document

        ops = compile_part(spec, resolved, self.templates.get("part", ""), self.holes_via)
        self._recycle_if_needed()
        self._builds += 1
        slots = slot_wall_plan(resolved)
        drills = drill_wall_plan(resolved)
        backup = nullcontext()
        if slots or drills:
            destination = out_dir / (spec.name + self.ext["part"])
            if self.sw.GetOpenDocumentByName(str(destination)) is not None:
                raise CadError(TARGET_BUSY, f"{spec.name}: close the existing part before rebuilding")
            backup = self._preserve_build_files(out_dir, spec.name, [destination])
        with backup, self._close_opened_documents():
            ex, regen = self._run(ops, out_dir, spec.name)
            self._observe_project_memory()
            digest = None
            if getattr(self, "_saved_part_guard", None):
                if (ex.saved_path != out_dir / (spec.name + self.ext["part"]) or ex.saved_path.is_symlink()
                        or Path(ex.model.GetPathName()).resolve() != ex.saved_path.resolve() or ex.model.GetSaveFlag()):
                    raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: expected the clean generated part")
                digest = _digest(ex.saved_path)
            close_document(self.sw, ex)
            if (slots or drills or spec.cylinder_seat) and self.sw.GetOpenDocumentByName(str(ex.saved_path)) is not None:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: part still loaded after save")
            if spec.material_density_kg_m3 is not None or spec.cylinder_seat or slots or drills:
                with self._native_document(ex.saved_path, close_after=True) as saved:
                    if spec.material_density_kg_m3 is not None:
                        saved.op_measure_mass(expect_density_kg_m3=resolved.density, expect_material=resolved.material)
                        ex.readback.update(saved.readback)
                    SolidWorksAdapter._check_saved_part(ex.readback, saved, spec, resolved, drills, slots)
            if digest is not None:
                ex.readback.update(_saved_part_measurements(self, ex.saved_path, spec, digest))
        measured = {key: ex.readback[key] for key in ("material", "density_kg_m3", "volume_mm3",
                                                     "bbox_bounds_mm", "saved_part_sha256",
                                                     "mapped_grade", "material_database", "override_mass", "shaft_end_tapers",
                                                     "cylinder_seat", "saved_slot_walls", "saved_drill_walls") if key in ex.readback}
        return BuildResult(ex.saved_path, regen, {"mass_kg": ex.readback.get("mass_kg"),
                                                  "bbox_mm": ex.readback.get("bbox_mm"), "source": "cad",
                                                  **ex.readback.get("shaft", {}), **measured})

    @staticmethod
    def _check_saved_part(result, saved, spec, resolved, drills, slots):
        if drills:
            from .hole_faces import read_drill_walls

            try:
                walls = read_drill_walls(saved, drills)
                result["saved_drill_walls"] = match_drill_walls(drills, walls)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: {exc}") from exc
        if slots:
            from .hole_faces import read_slot_faces

            try:
                result["saved_slot_walls"] = match_slot_walls(slots, read_slot_faces(saved))
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: {exc}") from exc
        if spec.cylinder_seat:
            from ...seat_walls import verify_seat_walls
            from .hole_faces import read_seat_walls
            walls = read_seat_walls(saved)
            try:
                result["cylinder_seat"] = verify_seat_walls(resolved, walls)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: {exc}") from exc

    def read_recovery_part(self, path, spec, resolved):
        """Repeat saved-part checks before registering a copy in a new change."""
        from .executor import OpFailed

        with self._cold_saved_native(path, set()), self._native_document(path, close_after=True) as ex:
            try:
                data = self._read_native_document(ex)
                if data.get("kind") != "part" or ex.op_collect_feature_errors()["warnings"]:
                    raise OpFailed("expected a clean part")
                if spec.material_density_kg_m3 is None:
                    ex.op_measure_mass(mapped_grade=resolved.material)
                else:
                    ex.op_measure_mass(expect_density_kg_m3=resolved.density, expect_material=resolved.material)
                if ex.readback.get("override_mass") is not False:
                    raise OpFailed("cannot verify an unmodified native mass")
                data.update(ex.readback)
                SolidWorksAdapter._check_saved_part(data, ex, spec, resolved, drill_wall_plan(resolved), slot_wall_plan(resolved))
                return data
            except OpFailed as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: {exc}") from exc

    def build_assembly(self, spec, resolved, out_dir, component_files) -> BuildResult:
        ops = compile_assembly(spec, resolved, {k: str(v) for k, v in component_files.items()}, self.library_root)
        trials = _socket_trial_instances(resolved)
        trial_files = {}
        for trial in trials:
            path = Path(component_files[trial.component])
            if path.is_symlink() or path.resolve() != out_dir.resolve() / trial.source.source.removeprefix("file:"):
                raise CadError(CHECKS_NOT_PASSED, f"{trial.id}: unexpected socket trial file")
            filename = str(path.resolve())
            if filename not in trial_files:
                try:
                    trial_files[filename] = _digest(path).hex()
                except OSError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{trial.id}: missing socket trial file") from exc
        self._recycle_if_needed()
        self._builds += 1
        if trials:
            paths = [out_dir / f"{spec.name}{self.ext['assembly']}"]
            with self._preserve_build_files(out_dir, spec.name, paths):
                with self._close_opened_documents():
                    ex, regen = self._run(ops, out_dir, spec.name)
                self._remember_trial_print(ex, trials, trial_files)
        elif any(op.op == "reopen_verify_workspace_components" for op in ops):
            paths = [out_dir / f"{spec.name}{self.ext['assembly']}"]
            ex, regen = self._run_with_backup(ops, out_dir, spec.name, paths)
        else:
            with self._close_opened_documents():
                ex, regen = self._run(ops, out_dir, spec.name)
        rb = ex.readback
        extra = {"interferences": rb["interferences"]} if "interferences" in rb else {}
        measured = {"source": "cad"}
        if "bbox_bounds_mm" in rb:
            bounds = measured["bbox_bounds_mm"] = rb["bbox_bounds_mm"]
            measured["bbox_mm"] = [bounds[i+1]-bounds[i] for i in (0, 2, 4)]
        if "saved_workspace_occurrences" in rb:
            measured["saved_workspace_occurrences"] = rb["saved_workspace_occurrences"]
        if any(i.source.source.startswith("lib:") for i in resolved.instances):
            self._assembly_library_inputs(ex.saved_path, resolved, inserted=component_files)
        return BuildResult(ex.saved_path, regen, measured, extra)

    def _remember_trial_print(self, ex, trials, files):
        from weakref import WeakKeyDictionary

        assembly = ex.saved_path.resolve()
        saved = ex.readback.get("saved_workspace_occurrences", {})
        fixed = set(saved.get("placements", {}).get("fixed", ()))
        names = saved.get("occurrences", {})
        bindings = {}
        for trial in trials:
            name = names.get(trial.id)
            if not name or trial.id not in fixed or not trial.source.native_configuration:
                raise CadError(CHECKS_NOT_PASSED, f"{trial.id}: missing saved fixed socket trial occurrence")
            bindings[trial.id] = dict(name=name, configuration=trial.source.native_configuration,
                                      file=trial.source.source.removeprefix("file:"))
        if len({value["name"] for value in bindings.values()}) != len(trials):
            raise CadError(CHECKS_NOT_PASSED, "Duplicate saved socket trial occurrence")
        _check_socket_files(files)
        proof = dict(trial_bindings=bindings, trial_sha256={**files, str(assembly): _digest(assembly).hex()})
        # Checkpoints deep-copy the model and may restore an earlier build at
        # the same path. Keep only an opaque identity on the in-memory instances.
        # Its last live copy owns the lifetime of this adapter's readback.
        history = self.__dict__.setdefault("_trial_print_history", WeakKeyDictionary())
        key = _TrialBuild()
        history[key] = (assembly, proof)
        for trial in trials:
            trial._sw_trial_build = key

    def _assembly_library_inputs(self, model_file, model, *, inserted=None):
        """Keep an established source even if a library or workspace file disappears."""
        from urllib.parse import parse_qsl

        sources = {i.source.source: i for i in model.instances if i.source.source.startswith("lib:")}
        if not sources:
            return {}
        assembly = Path(model_file).resolve()
        work = assembly.parent
        history = getattr(self, "_library_print_history", None)
        if history is None:
            history = self._library_print_history = {}
        signature = _digest(assembly) if assembly.is_file() else None
        previous, known = history.get(assembly, (None, {}))
        if inserted is not None or previous != signature:
            known = {}
        saved = set()
        if inserted is None and signature and self.memory_hard_limit_mb and self.sw is None:
            self._recycle_if_needed()
        if inserted is None and signature and getattr(self, "sw", None) is not None:
            # Search disabled: a relocated same-name part is not the persisted source.
            saved = self.reference_paths(assembly) or set()
        resolved = {}
        for key, instance in sources.items():
            source = instance.source
            code, _, query = key[4:].partition("?")
            template = (Path(self.library_root) / f"{code}.SLDPRT").resolve() if self.library_root else None
            physical = work / f"{source.part_no}.SLDPRT" if parse_qsl(query) else template
            envelope = work / f"PH_{source.part_no}.SLDPRT"
            if inserted is not None:
                path = inserted.get(instance.component, physical)
                path = Path(path).resolve() if path else None
            elif key in known:
                path = Path(known[key][0])
            elif physical in saved:
                path = physical
            elif envelope in saved:
                path = envelope
            elif template and template.is_file():
                path = physical
            else:
                path = envelope if envelope.is_file() else None
            if path is None:
                continue  # No known source on a legacy, count-only drawing.
            if inserted is None and saved and path not in saved:
                raise CadError(CHECKS_NOT_PASSED, f"{assembly.name}: missing or changed library reference {path.name}")
            try:
                digest = _digest(path).hex()
            except OSError as exc:
                if inserted is None:
                    raise CadError(CHECKS_NOT_PASSED, f"{assembly.name}: unreadable library component {path.name}") from exc
                # Retain the expected path even if the copy failed at insertion.
                # A missing file must not downgrade the later drawing check.
                digest = None
            if key in known and known[key][2] and known[key][2] != digest:
                raise CadError(CHECKS_NOT_PASSED, f"{assembly.name}: library component changed: {path.name}")
            resolved[key] = (str(path), path == envelope, digest)
        history[assembly] = signature, resolved
        return resolved

    def _drawing_ops(self, plan, model_file, model):
        library_files = self._assembly_library_inputs(model_file, model) if plan.model_kind == "assembly" else {}
        ops = compile_model_drawing(plan, model_file, model, self.templates, self.holes_via, library_files=library_files)
        if plan.model_kind == "assembly" and (trials := _socket_trial_instances(model)):
            key = getattr(trials[0], "_sw_trial_build", None)
            record = getattr(self, "_trial_print_history", {}).get(key) if key is not None else None
            if (not record or record[0] != Path(model_file).resolve()
                    or any(getattr(i, "_sw_trial_build", None) is not key for i in trials)
                    or set(record[1]["trial_bindings"]) != {i.id for i in trials}):
                raise CadError(CHECKS_NOT_PASSED, "Rebuild the socket trial to verify its saved fixed occurrences")
            _, proof = record
            _check_socket_files(proof["trial_sha256"])
            export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
            export["print_plan"]["assembly_source"].update(deepcopy(proof))
        return ops

    def measure_drawing_frame_left(self, sheet, size_mm, projection):
        from ...ir.drawing import sheet_template_key
        from .executor import drawing_template, stock_sheet_format
        from .table_layout import _sheet_format_lines, sheet_frame_left_mm

        if self.sw is None and self.memory_hard_limit_mb:
            self._recycle_if_needed()
        key = sheet_template_key(sheet, size_mm)
        template = drawing_template(self.sw, self.constants, self.templates, sheet, key)
        sheet_format = stock_sheet_format(self.sw, self.constants, self.templates, key, template)
        fingerprints = []
        for name in (template, sheet_format):
            if isinstance(name, str) and name and Path(name).is_file():
                path = Path(name).resolve()
                stat = path.stat()
                fingerprints.append((path, stat.st_size, stat.st_mtime_ns))
        if not fingerprints:
            return None
        cache = getattr(self, "_drawing_frame_cache", None)
        if cache is None:
            cache = self._drawing_frame_cache = {}
        signature = key, tuple(size_mm), projection, tuple(fingerprints)
        if signature not in cache:
            self._recycle_if_needed()
            ex = self._executor()
            try:
                ex.op_new_drawing(sheet, template, *size_mm, 1., projection)
                native = ex._qi(ex.model.GetCurrentSheet(), "Sheet")
                lines = list(_sheet_format_lines(ex, native))
                cache[signature] = sheet_frame_left_mm(lines, *size_mm)
            finally:
                if ex.model is not None:
                    ex.op_close_document()
        return cache[signature]

    def build_drawing(self, plan, model_file, out_dir, model) -> BuildResult:
        from ..native import NativeOp
        from . import plate_drawing, plate_hole_table, plate_pitch
        from .plate import control_datum
        from .workspace_bom_properties import prepare_workspace_bom

        ops = self._drawing_ops(plan, model_file, model)
        if plan.model_kind == "part" and control_datum(model, self.holes_via) is not None:
            groups = plate_drawing.plan_groups(ops, plan)
            table = plate_hole_table.planned(ops, plan, model)
            if groups or table is not None:
                index = next(i for i, op in enumerate(ops) if op.op == "save_as")
                ops.insert(index, NativeOp("record_plate_drawing", {"groups": groups, "table": table,
                                                                    "pitches": plate_pitch.planned(ops, model) if groups else {},
                                                                    "centers": plate_drawing.centers(model)}))
        self._recycle_if_needed()
        self._builds += 1
        workspace_bom_properties = []
        if plan.model_kind == "assembly":
            with prepare_workspace_bom(self, plan, model, model_file, out_dir) as workspace_bom_properties:
                ex, regen = self._build_checked_drawing(ops, out_dir, plan.name)
        else:
            ex, regen = self._build_checked_drawing(ops, out_dir, plan.name)
        rendered = {"dim_count": ex.readback.get("dim_count", 0), "notes": ex.readback.get("notes", [])}
        rendered["operation_failures"] = drawing_operation_failures(ops, ex.log, REQUIRED_DRAWING_OPERATIONS)
        if signature := (ex.readback.get("drawing_pdf_inspection") or {}).get("design_signature"):
            rendered["design_signature"] = signature
        for k in ("bom_rows", "balloon_items", "cut_list_rows", "weld_symbols", "sections", "hole_table_rows", "gdt_native", "gdt_fallback", "revision_rows", "leaders_attached"):  # 回读到才核对（D011~D014）
            if ex.readback.get(k) or (k in ("revision_rows", "bom_rows", "balloon_items") and k in ex.readback):
                rendered[k] = ex.readback[k]
        return BuildResult(ex.saved_path, regen, extra={"rendered": rendered, "exports": ex.readback.get("exports", []),
                           **({"drawing_pdf_inspection": printing}
                              if (printing := ex.readback.get("drawing_pdf_inspection")) is not None else {}),
                           "expects_overall_dimensions": any(op.op == "record_overall_dimension_bindings" for op in ops),
                           "expects_native_bom": any(op.op in ("bom_table", "bom_balloons") for op in ops),
                           **({"workspace_bom_properties": workspace_bom_properties} if workspace_bom_properties else {}),
                           "native_ordinate_values": ex.readback.get("native_ordinate_values", {})})

    def _build_checked_drawing(self, ops, out_dir, name):
        paths = [out_dir / f"{name}{suffix}" for suffix in (self.ext["drawing"], ".pdf")]
        return self._run_with_backup(ops, out_dir, name, paths)

    def _run_with_backup(self, ops, out_dir, name, paths):
        with self._preserve_build_files(out_dir, name, paths), self._close_opened_documents():
            return self._run(ops, out_dir, name)

    @contextmanager
    def _preserve_build_files(self, out_dir, name, paths):
        """Restore existing output files if the saved native checks fail."""
        backup = Path(mkdtemp(prefix=".solidworks-build-", dir=out_dir.resolve()))
        cleanup = True
        try:
            for path in paths:
                if path.is_file():
                    shutil.copy2(path, backup / path.name)
            try:
                yield
            except Exception:
                try:
                    for path in paths:
                        original = backup / path.name
                        if original.is_file():
                            if not path.is_file() or _digest(path) != _digest(original):
                                original.replace(path)
                        else:
                            path.unlink(missing_ok=True)
                except OSError as exc:
                    cleanup = False
                    raise CadError(NATIVE_ERROR, f"Could not restore the previous SolidWorks outputs for {name}",
                                   hint=f"Backup directory: {backup}; {exc}") from exc
                raise
        finally:
            if cleanup:
                shutil.rmtree(backup)

    def plate_drawing_views(self, drawing):
        from .plate_drawing import read_recipe

        ex = self._executor()
        path = drawing.resolve()
        self.unload_generated([path])
        try:
            ex.op_open_document(str(path), readonly=True)
            recipe = read_recipe(ex)
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"SolidWorks could not read the original views of {path.name}: {exc}") from exc
        finally:
            self.unload_generated([path])
        return [role for role, _ in recipe["views"]] if recipe is not None else None

    def capture_plate_drawing(self, drawing, model_file, model, plan):
        from . import plate_drawing, plate_hole_table, plate_pitch
        from .compile import SW_VIEW

        path, source = drawing.resolve(), model_file.resolve()
        digest = _digest(path)
        try:
            with self._release_drawing(path, {source}, readonly=True) as ex:
                tolerances = ex.drawing_annotation_references(precision_only=True)
                references = annotation_reference_report(tolerances)
                if references["dangling"]:
                    raise CadError(CHECKS_NOT_PASSED, f"{path.name} has unresolved native tolerance frames",
                                   hint=str(references["dangling_details"]))
                recipe = plate_drawing.read_recipe(ex)
                if recipe is None:
                    ops = self._drawing_ops(plan, source, model)
                    groups = plate_drawing.plan_groups(ops, plan)
                    table = plate_hole_table.planned(ops, plan, model)
                    if not groups and table is None:
                        if tolerances:
                            raise CadError(CAPABILITY_UNSUPPORTED, f"SolidWorks cannot reissue {path.name} and retain its native tolerance frames")
                        return None
                    planned_roles = {view.type for view in plan.views}
                    orientations = {role: view for role, view in SW_VIEW.items() if role in planned_roles}
                    views = plate_drawing.legacy_views(ex, orientations)
                    pitches = plate_pitch.planned(ops, model) if groups else {}
                    recipe = plate_drawing.recover(ex, views, groups, model, table, pitches)
                plate_drawing.verify_current(ex, recipe)
                tag_positions = plate_drawing.table_tag_positions(ex, recipe)
            if _digest(path) != digest:
                raise CadError(NATIVE_ERROR, f"SolidWorks drawing {path.name} changed during baseline readback")
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"SolidWorks could not verify the plate drawing baseline {path.name}: {exc}") from exc
        rows = recipe.get("hole_table", {}).get("rows", ())
        return _SolidWorksPlateBaseline(tuple(role for role, _ in recipe["views"]), digest, recipe, tag_positions,
                                        hole_tags={(row["group"], row["index"]): row["tag"] for row in rows},
                                        tolerance_frames=tolerances)

    def revise_plate_drawing(self, drawing, plan, model_file, out_dir, model, *, baseline=None):
        from . import plate_drawing, plate_hole_table, plate_pitch

        path, source = drawing.resolve(), model_file.resolve()
        if path != (out_dir / f"{plan.name}{self.ext['drawing']}").resolve() or source.parent != path.parent:
            raise CadError(NATIVE_ERROR, "SolidWorks plate revision requires the drawing and its master in one package")
        require_cold_export(set(self._open_documents()), {path})
        original, master = _digest(path), _digest(source)
        if baseline is not None and baseline.digest != original:
            raise CadError(NATIVE_ERROR, "SolidWorks drawing changed after its hole location baseline was read")
        ops = self._drawing_ops(plan, source, model)
        groups = plate_drawing.plan_groups(ops, plan)
        table = plate_hole_table.planned(ops, plan, model)
        pitches = plate_pitch.planned(ops, model) if groups else {}
        with NamedTemporaryFile(prefix="cadmcp-sw-plate-", suffix=path.suffix, dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
        extra = {}
        try:
            shutil.copyfile(path, staged)
            if _digest(staged) != original:
                raise CadError(NATIVE_ERROR, "SolidWorks drawing changed while staging its revision")
            with self._release_drawing(staged, {source}, readonly=False) as ex:
                recipe = plate_drawing.read_recipe(ex)
                if recipe is None and baseline is not None:
                    recipe = deepcopy(baseline.recipe)
                if recipe is not None:
                    converting = bool(table is not None and recipe["groups"])
                    before = plate_drawing.content(ex, recipe, replacing_locations=converting)
                    positions, layout = plate_drawing.revise(ex, recipe, groups, plate_drawing.centers(model), table,
                                                             tag_positions=baseline.tag_positions if baseline else None,
                                                             pitches=pitches)
                    if baseline is not None and baseline.tolerance_frames is not None:
                        references = ex.verify_drawing_annotation_references(baseline.tolerance_frames, precision_only=True)
                        if references["dangling"]:
                            raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed native tolerance frames before save",
                                           hint=str(references["dangling_details"]))
                    ex.op_save_document()
            if recipe is None:
                result = self.build_drawing(plan, model_file, out_dir, model)
                result.regen["warnings"].append("SolidWorks rebuilt this drawing because it had no registered plate ordinate groups")
                return result
            with self._release_drawing(staged, {source}, readonly=True) as ex:
                if plate_drawing.read_recipe(ex) != recipe:
                    raise CadError(NATIVE_ERROR, "SolidWorks lost the saved plate ordinate recipe")
                table_rows = plate_drawing.verify_current(ex, positions=positions)
                if plate_drawing.content(ex, recipe, replacing_locations=converting) != before or ex.op_count_dangling()["dangling"]:
                    raise CadError(NATIVE_ERROR, "SolidWorks plate revision changed original drawing content")
                rendered = ex.op_readback_annotations()
                if table_rows is not None:
                    rendered["hole_table_rows"] = table_rows
                    extra["hole_table_box"] = plate_drawing.table_placement(ex, recipe, layout)
                if layout is not None:
                    rendered["hole_table_fits"] = True
            if _digest(path) != original or _digest(source) != master:
                raise CadError(NATIVE_ERROR, "SolidWorks drawing or master changed during plate revision")
            staged.replace(path)
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"SolidWorks could not revise plate drawing {path.name}: {exc}") from exc
        finally:
            staged.unlink(missing_ok=True)
        return BuildResult(path, {"status": "ok", "errors": [], "warnings": []},
                           extra={"rendered": rendered, **extra})

    # ---- 修改现有模型 ----
    def _edit_run(self, path: Path, ops, tag: str, *, out_dir: Path | None = None):
        from ..native import NativeOp
        ex = self._executor()
        res = ex.run([NativeOp("open_document", {"path": str(path)}), *ops],
                     path.parent if out_dir is None else out_dir, f"{path.stem}.{tag}")
        return ex, res

    def measure_part_properties(self, path: Path, configuration: str | None) -> dict[str, Any]:
        from .part_properties import measure

        return measure(self, path, configuration)

    def read_saved_plate(self, path: Path):
        from .hole_faces import read_plate

        return read_plate(self, path)

    def measure_side_locator(self, path, member, request, *, base, study=None):
        from .side_locator import measure

        return measure(self, path, member, request, base=base, study=study)

    def measure_socket(self, path: Path, configuration: str | None, probe):
        from .socket_measurement import measure

        return measure(self, path, configuration, probe)

    def measure_mass_frame(self, path: Path, configuration: str | None) -> dict[str, Any]:
        from .part_properties import measure

        return measure(self, path, configuration, with_inertia=True)

    def measure_face_clearance(self, path: Path, probe):
        from .face_probe import measure

        return measure(self, path, probe)

    def measure_placed_pair(self, paths, members, before_open):
        from .placed_pair import measure

        return measure(self, paths, members, before_open)

    def compare_part_solids(self, paths, configurations):
        from .part_properties import coincidence

        return coincidence(self, paths, configurations)

    def inspect(self, path: Path) -> dict[str, Any]:
        return self.inspect_with_hole_walls(path, [])

    def inspect_with_view_layout(self, path: Path) -> dict[str, Any]:
        from .view_dimensions import read

        if path.suffix.lower() != ".slddrw":
            raise CadError(CAPABILITY_UNSUPPORTED, "view layout requires a SolidWorks drawing")
        with self._close_opened_documents(), self._native_document(path) as ex:
            ex.op_inspect()
            return {**ex.readback["inspect"][0], "view_layout": read(ex, None)}

    def inspect_with_hole_walls(self, path: Path, features: list[str], *, tap_layout=False) -> dict[str, Any]:
        from ..native import NativeOp
        # Preflight inspection must not add files before the transaction checkpoint.
        # Keep failed operation logs outside the model directory for diagnostics.
        log_dir = Path(mkdtemp(prefix="cadmcp-sw-inspect-"))
        succeeded = False
        try:
            with self._close_opened_documents():
                options = {"wall_features": features} if features else {}
                if tap_layout:
                    options["tap_layout"] = True
                ex, res = self._edit_run(path, [NativeOp("inspect", options)], "inspect", out_dir=log_dir)
            if res["status"] == "errors":
                raise CadError(NATIVE_ERROR, f"inspect {path.name} failed",
                               hint=f"查看 {log_dir / (path.stem + '.inspect.oplog.json')}")
            result = ex.readback["inspect"][0]
            succeeded = True
            return result
        finally:
            if succeeded:
                shutil.rmtree(log_dir)

    def apply_edits(self, path: Path, edits: list[Any], *, datum_updates=()) -> dict[str, Any]:
        from ..native import NativeOp
        from .plate import MARKER as PLATE_MARKER

        if any(e.op == "reattach_ordinate" for e in edits):
            if datum_updates or any(e.op != "reattach_ordinate" for e in edits):
                raise CadError(SPEC_INVALID, "ordinate repair requires a drawing-only edit request")
            return self._apply_ordinate_repairs(path, edits)
        if any(e.op == "rebuild_bom_balloon" for e in edits):
            if datum_updates or any(e.op != "rebuild_bom_balloon" for e in edits):
                raise CadError(SPEC_INVALID, "BOM balloon repair requires a drawing-only edit request")
            return self._apply_bom_balloon_repairs(path, edits)
        if any(e.op == "set_property" and e.name.casefold() == PLATE_MARKER.casefold() for e in edits):
            return {"regen": {"status": "errors", "errors": [f"{PLATE_MARKER} is reserved for plate validation"]}, "after": None}
        ops = []
        before = self.inspect(path)
        units = {d["name"]: d.get("unit", "mm") for d in before.get("dimensions", [])}
        locations = {v["name"]: v for v in before.get("variables", ()) if v.get("kind") == "signed"}
        overrides = {}
        for e in edits:
            if e.op == "set_dimension":
                ops.append(NativeOp("set_dimension", {"name": e.name, "value": e.value, "unit": units.get(e.name, "mm")}))
                overrides[e.name] = e.value
            elif e.op == "set_variable":
                if location := locations.get(e.name):
                    name, offset = location["dimension"], e.value - location["datum_mm"]
                    if not math.isfinite(offset) or offset <= 0:
                        return {"regen": {"status": "errors", "errors": [f"{e.name} must remain inside the plate locating datum"]},
                                "after": None}
                    ops.append(NativeOp("set_dimension", {"name": name, "value": offset, "unit": "mm"}))
                    overrides[name] = offset
                else:
                    ops.append(NativeOp("set_variable", {"name": e.name, "value": e.value}))
            elif e.op == "set_property":
                ops.append(NativeOp("set_custom_properties", {"properties": {e.name: e.value}}))
            elif e.op == "suppress":
                ops.append(NativeOp("suppress", {"feature": e.feature, "suppressed": e.suppressed}))
            elif e.op == "set_material":
                ops.append(NativeOp("set_material", {"database": "", "name": e.material}))
            elif e.op == "replace_component":
                ops.append(NativeOp("replace_component", {"instance": e.instance, "file": e.file,
                                                          "all_instances": e.all_instances}))
        datums = [self._datum_arguments(datum) for datum in datum_updates]
        ops.extend(NativeOp("update_offset_placement_datum", datum) for datum in datums)
        ops += [NativeOp("rebuild", {}), NativeOp("collect_feature_errors", {})]
        ops.extend(NativeOp("verify_placement_datum", datum) for datum in datums)
        if path.suffix.upper() == ".SLDPRT":
            ops.append(NativeOp("verify_shaft", {}))
            ops.append(NativeOp("verify_plate", {"overrides": overrides}))
        inspect_args = {"requested_dimensions": {e.name: units.get(e.name, "mm") for e in edits if e.op == "set_dimension"}}
        verify_args = {"edits": [e.model_dump() for e in edits], "configuration": before.get("configuration")}
        ops += [NativeOp("inspect", inspect_args), NativeOp("verify_edit_values", verify_args), NativeOp("save_document", {})]
        with self._close_opened_documents():
            ex, res = self._edit_run(path, ops, "edit")
            if ex.model is not None:
                ex.op_close_document()
        regen = {"status": res["status"], "oplog": str(path.parent / f"{path.stem}.edit.oplog.json"),
                 "errors": [f"{r['op']}: {r['error']}" for r in res["log"] if not r["ok"]]}
        if res["status"] == "errors":
            return {"regen": regen, "after": before}
        if path.resolve() in self._open_documents():
            raise CadError(NATIVE_ERROR, f"SolidWorks kept {path.name} loaded after saving, so its saved edits could not be verified")
        digest = _digest(path)
        with self._close_opened_documents(), self._native_document(path, configuration=before.get("configuration")) as cold:
            for datum in datums:
                cold.op_verify_placement_datum(**datum)
            cold.op_inspect(**inspect_args)
            verification = cold.op_verify_edit_values(**verify_args)
            after = cold.readback["inspect"][-1]
        if _digest(path) != digest:
            raise CadError(NATIVE_ERROR, f"SolidWorks file changed during saved edit readback: {path}")
        if datums:
            regen["part_datum_sha256"] = digest.hex()
        return {"regen": regen, "after": after, "native_file": str(path.resolve()),
                "saved_edit_verification": {**verification, "sha256": digest.hex(),
                                            **({"configuration": after["configuration"]} if "configuration" in after else {})}}

    def _ordinate_repair_part(self, path):
        saved = self.reference_paths(path)
        refs = {self._reference_path(ref, path.parent).resolve() for ref in self.references(path) or ()}
        if (not saved or len(saved) != 1 or len(refs) != 1
                or (part := next(iter(refs))).suffix.upper() != ".SLDPRT" or not part.is_file()):
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} needs one resolved SolidWorks part reference for ordinate repair")
        stored = next(iter(saved))
        if stored == part:
            return part, None
        if stored.exists() or stored.name.casefold() != part.name.casefold() or part.parent != path.parent:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} resolved to an unexpected part instead of {stored}")
        return part, stored

    def preview_ordinate_repairs(self, path, edits):
        from . import ordinate_repair

        part, _ = self._ordinate_repair_part(path)
        with self._close_opened_documents(), self._native_document(path) as ex:
            loaded, missing = ex.native_references()
            if set(loaded) != {part} or missing:
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} loaded a different part or an unresolved view")
            return [{**row, "reference": str(part)} for row in ordinate_repair.preview(ex, edits)]

    def _apply_ordinate_repairs(self, path, edits):
        from . import ordinate_repair

        part, missing_path = self._ordinate_repair_part(path)
        part_digest = _digest(part)
        if missing_path is not None:
            self.retarget(path, {}, by_path={missing_path: part})
            if self.reference_paths(path) != {part}:
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} did not bind the resolved workspace part")
        with self._release_drawing(path, {part}, readonly=False) as ex:
            baseline, presentation = ordinate_repair.apply(ex, edits)
            if _digest(part) != part_digest:
                raise CadError(CHECKS_NOT_PASSED, f"{part.name} changed during ordinate repair")
            ex.op_save_document()
        digest = _digest(path)
        with self._release_drawing(path, {part}, readonly=True) as cold:
            measurements = ordinate_repair.verify(cold, edits, baseline, presentation)
            cold.op_inspect()
            after = cold.readback["inspect"][-1]
        if _digest(path) != digest or _digest(part) != part_digest:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} or its part reference changed during saved ordinate readback")
        return {"regen": {"status": "ok", "errors": [], "warnings": []}, "after": after,
                "native_file": str(path), "saved_edit_verification": {
                    "sha256": digest.hex(), "commands": [], "ordinate_repairs": measurements,
                    "reference_sha256": {str(part): part_digest.hex()},
                }}

    def _bom_balloon_drawing_references(self, path):
        references = self.reference_paths(path) or set()
        if not any(ref.suffix.casefold() == ".sldasm" for ref in references) or not all(ref.is_file() for ref in references):
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} needs resolved assembly drawing references for BOM balloon repair")
        return references

    def preview_bom_balloon_repairs(self, path, edits):
        from . import bom_balloon_repair
        from .executor import OpFailed

        references = self._bom_balloon_drawing_references(path)
        try:
            with self._release_drawing(path, references, readonly=True) as ex:
                return bom_balloon_repair.preview(ex, edits)
        except OpFailed as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} failed BOM balloon repair preflight", hint=str(exc)) from exc

    def _apply_bom_balloon_repairs(self, path, edits):
        from . import bom_balloon_repair
        from .executor import OpFailed

        references = self._bom_balloon_drawing_references(path)
        digests = {ref: _digest(ref) for ref in references}
        try:
            with self._release_drawing(path, references, readonly=False) as ex:
                plan = bom_balloon_repair.preview(ex, edits)
                for row in plan:
                    ref = Path(row["reference"]).resolve()
                    if ref not in digests:
                        digests[ref] = _digest(ref)
                measurements, protected = bom_balloon_repair.apply(ex, plan)
                if any(_digest(ref) != digest for ref, digest in digests.items()):
                    raise OpFailed("A BOM balloon's reference changed during drawing repair")
                ex.op_save_document()
            digest = _digest(path)
            with self._release_drawing(path, references, readonly=True) as ex:
                repaired = bom_balloon_repair.verify(ex, measurements, protected)
                ex.op_inspect()
                after = ex.readback["inspect"][-1]
            if _digest(path) != digest or any(_digest(ref) != original for ref, original in digests.items()):
                raise OpFailed("The repaired drawing or its references changed during readback")
        except OpFailed as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} failed BOM balloon repair", hint=str(exc)) from exc
        return {"regen": {"status": "ok", "errors": [], "warnings": []}, "after": after, "native_file": str(path),
                "saved_edit_verification": {"sha256": digest.hex(), "commands": [], "bom_balloon_repairs": repaired,
                                            "reference_sha256": {str(ref): content.hex() for ref, content in digests.items()}}}

    def prepare_edit_save(self, path: Path, dependents: list[Path]) -> None:
        paths = [*dependents, path]
        self._require_saved_measurement_documents(paths, self._open_documents(), operation="原生改版")
        self.unload_generated(paths)

    def inspect_saved_controls(self, path: Path, configuration: str | None) -> dict[str, Any]:
        self.prepare_edit_save(path, [])
        with self._close_opened_documents(), self._native_document(path, configuration=configuration) as ex:
            ex.op_inspect()
            return ex.readback["inspect"][-1]

    def library_path(self, code: str) -> Path | None:
        f = Path(self.library_root) / f"{code}.SLDPRT" if self.library_root else None
        return f if f is not None and f.exists() else None

    def saved_model_links(self, path: Path) -> list[dict]:
        """Only report persisted links. Do not add context edges to the assembly build graph."""
        if path.suffix.lower() not in (".sldprt", ".sldasm"):
            raise CadError(SPEC_INVALID, "expected a SolidWorks part or assembly")
        pairs = self.sw.GetDocumentDependencies2(str(path), False, False, False) or ()
        if len(pairs) % 2 or any(not isinstance(v, str) or not v.strip() for v in pairs):
            raise CadError(NATIVE_ERROR, f"invalid saved model dependencies in {path}")
        return [dict(name=name, saved_path=value) for name, value in zip(pairs[::2], pairs[1::2])]

    def references(self, path: Path, *, search: bool = True) -> list[str] | None:
        if path.suffix.upper() not in (".SLDASM", ".SLDDRW"):
            return None
        deps = self.sw.GetDocumentDependencies2(str(path), False, search, False) or []
        if len(deps) % 2 or any(not isinstance(ref, str) or not ref for ref in deps[1::2]):
            raise CadError(NATIVE_ERROR, f"invalid SolidWorks reference list in {path}")
        return [str(d) for d in deps[1::2]]  # [名称, 路径, 名称, 路径, …]

    def saved_reference_paths(self, path: Path, directory: Path) -> set[Path] | None:
        refs = self.references(path, search=False)
        return {self._reference_path(ref, directory) for ref in refs} if refs is not None else None

    def reference_paths(self, path: Path, preload=()) -> set[Path] | None:
        refs = self.saved_reference_paths(path, path.parent)
        return {ref.resolve() for ref in refs} if refs is not None else None

    def require_cold_external_references(self, paths: set[Path]) -> None:
        if paths:
            require_cold_export(set(self._open_documents()), paths)

    def refresh(self, path: Path, preload: list[Path] | None = None, *, defer_pdf: bool = False,
                drawing_weight: str | None = None, expected_annotations: list[dict] | None = None,
                accept_native_ordinates: bool = False) -> dict[str, Any]:
        from ..native import NativeOp
        from .plate_drawing import verify_saved_finish

        is_drawing = path.suffix.upper() == ".SLDDRW"
        ops = [NativeOp("rebuild", {})]
        if is_drawing:
            if expected_annotations is not None:
                ops.append(NativeOp("check_drawing_annotation_references", {"baseline": expected_annotations}))
            sources = [str(p.resolve()) for p in preload or ()]
            plate_options = {}
            if accept_native_ordinates:
                plate_options["refresh_sources"] = sources
            if drawing_weight is not None:
                plate_options["resize_sources"] = sources
            ops.extend([NativeOp("count_dangling", {"require_clear": True}), NativeOp("check_through_hole_callouts", {}),
                        NativeOp("verify_plate_drawing", plate_options),
                        NativeOp("verify_shaft_drawing", {"refresh": True, "expected_sources": [str(p) for p in preload or ()]})])
            if drawing_weight is not None:
                ops.append(NativeOp("set_custom_properties", {"properties": {"Weight": drawing_weight}}))
        else:
            ops.append(NativeOp("collect_feature_errors", {}))
        ops.append(NativeOp("save_document", {}))
        if is_drawing and not defer_pdf:
            ops.append(NativeOp("export", {"format": "pdf"}))
        with self._close_opened_documents(), self._preloaded(preload or ()):
            ex, res = self._edit_run(path, ops, "refresh")
            if ex.model is not None:
                ex.op_close_document()
            finish = ex.readback.get("plate_finish_refresh")
            if finish and res["status"] != "errors":
                try:
                    with self._native_document(path, close_after=True) as saved:
                        verify_saved_finish(saved, finish)
                except CadError as exc:
                    res["status"] = "errors"
                    res["log"].append({"op": "verify_plate_drawing", "ok": False, "error": exc.hint or exc.message})
        annotations = ex.readback.get("annotation_references", {})
        plate = ex.readback.get("plate_ordinate_refresh")
        failures = [row for row in res["log"] if not row["ok"]]
        return {"status": res["status"], **annotations, "dangling": max(ex.readback.get("dangling", 0), annotations.get("dangling", 0)),
                "exports": ex.readback.get("exports", []),
                **({"plate_ordinate_refresh": plate} if plate is not None and res["status"] != "errors" else {}),
                **({"plate_finish_refresh": finish} if finish is not None and res["status"] != "errors" else {}),
                **({"plate_ordinate_refresh_failed": True} if accept_native_ordinates and res["status"] == "errors"
                   and any(row["op"] == "verify_plate_drawing" for row in failures) else {}),
                **({"native_file": str(path.resolve())} if res["status"] != "errors" else
                   {"errors": [row["error"] for row in failures]})}

    def drawing_annotation_references(self, drawing: Path, preload: tuple[Path, ...] = ()) -> list[dict]:
        with self._close_opened_documents(), self._preloaded(preload), self._native_document(drawing) as ex:
            items = ex.drawing_annotation_references()
            annotation_index(items)
            return items

    def check_assembly_moves(self, path, native, moves, possible_followers, datums, parameters):
        from .executor import OpFailed

        with self._close_opened_documents(), self._native_document(path) as ex:
            if len(ex.model.GetConfigurationNames() or ()) != 1:
                raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks native placement edits require a single assembly configuration")
            try:
                controls = {}
                for native_id, (name, frame) in datums.items():
                    feature_id, driver = ex.placement_datum_identity(name)
                    controls[native_id] = PlacementDatumUpdate(feature_id, name, frame, driver)
                targets = {native_id: (datum.name, datum.feature_id) for native_id, datum in controls.items()}
                following = ex.op_move_fixed_occurrences(moves, followers=possible_followers, datum_targets=targets, check_only=True)
            except OpFailed as exc:
                raise CadError(CAPABILITY_UNSUPPORTED, str(exc)) from exc
            ex.op_inspect()
            variables = {row["name"] for row in ex.readback["inspect"][-1]["variables"]}
            if missing := parameters.keys() - variables:
                raise CadError(CAPABILITY_UNSUPPORTED, f"SolidWorks assembly variables are missing: {sorted(missing)}")
            return AssemblyPlacementControls(followers=following, datums=controls)

    @staticmethod
    def _datum_arguments(datum):
        return {"name": datum.name, "feature_id": datum.feature_id, "frame": datum.frame, "driver_ids": datum.driver_ids}

    def check_part_datums(self, path, changes):
        from .executor import OpFailed

        with self._close_opened_documents(), self._native_document(path) as ex:
            if len(ex.model.GetConfigurationNames() or ()) != 1:
                raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks native datum edits require a single part configuration")
            result = []
            try:
                for name, (original, revised) in changes.items():
                    feature_id, driver_ids = ex.placement_datum_identity(name, verify_frame=original)
                    result.append(PlacementDatumUpdate(feature_id, name, revised, driver_ids))
            except OpFailed as exc:
                raise CadError(CHECKS_NOT_PASSED, f"could not verify the original SolidWorks datum in {path.name}", hint=str(exc)) from exc
            return tuple(result)

    def verify_saved_datums(self, path, datums):
        from .executor import OpFailed

        self.prepare_edit_save(path, [])
        with self._close_opened_documents(), self._native_document(path) as ex:
            try:
                if len(ex.model.GetConfigurationNames() or ()) != 1:
                    raise OpFailed("saved datum verification requires a single configuration")
                for datum in datums:
                    ex.op_verify_placement_datum(**self._datum_arguments(datum))
            except OpFailed as exc:
                raise CadError(CHECKS_NOT_PASSED, f"could not verify saved SolidWorks datums in {path.name}", hint=str(exc)) from exc

    def move_assembly(self, path, moves, controls, parameters, preload):
        from ..native import NativeOp

        edits = [{"op": "set_variable", "name": name, "value": value} for name, value in parameters.items()]
        ops = [NativeOp("set_variable", {"name": name, "value": value}) for name, value in parameters.items()]
        targets = {native_id: (datum.name, datum.feature_id) for native_id, datum in controls.datums.items()}
        placement = {"moves": moves, "followers": controls.followers, "datum_targets": targets}
        datums = [self._datum_arguments(datum) for datum in controls.datums.values()]
        ops.append(NativeOp("move_fixed_occurrences", placement))
        ops.extend(NativeOp("update_offset_placement_datum", datum) for datum in datums)
        ops += [NativeOp("rebuild", {}),
                NativeOp("collect_feature_errors", {}), NativeOp("move_fixed_occurrences", {**placement, "verify_only": True}),
                *(NativeOp("verify_placement_datum", datum) for datum in datums),
                NativeOp("inspect", {}), NativeOp("verify_edit_values", {"edits": edits}), NativeOp("save_document", {})]
        with self._close_opened_documents(), self._preloaded(preload):
            ex, run = self._edit_run(path, ops, "placement")
            if ex.model is not None:
                ex.op_close_document()
            if run["status"] == "errors":
                return {"status": "errors", "errors": [row["error"] for row in run["log"] if not row["ok"]]}
            digest = _digest(path)
            with self._native_document(path) as cold:
                cold.op_move_fixed_occurrences(**placement, verify_only=True)
                for datum in datums:
                    cold.op_verify_placement_datum(**datum)
                cold.op_inspect()
                cold.op_verify_edit_values(edits)
                after = cold.readback["inspect"][-1]
        if _digest(path) != digest:
            raise CadError(CHECKS_NOT_PASSED, f"SolidWorks assembly {path.name} changed during saved placement readback")
        return {"status": run["status"], "native_file": str(path), "after": after, "placement_sha256": digest.hex()}

    def verify_drawing_annotation_references(self, drawing: Path, preload: tuple[Path, ...], baseline: list[dict]) -> dict:
        with self._close_opened_documents(), self._preloaded(preload), self._native_document(drawing) as ex:
            return ex.verify_drawing_annotation_references(baseline)

    @contextmanager
    def _preloaded(self, paths):
        opened = []
        try:
            for path in paths:
                loader = self._executor()
                already_open = self.sw.GetOpenDocumentByName(str(path)) is not None
                loader.op_open_document(str(path), readonly=True)
                if not already_open:
                    opened.append(loader)
            yield
        finally:
            for loader in reversed(opened):
                loader.op_close_document()

    def _record_standalone_unload(self, tracker):
        # Read only the connected application. Observation must not prevent
        # a successful build if the desktop is shutting down.
        try:
            app = self.sw._app
            pid = int(app.GetProcessID())
            documents = int(app.GetDocumentCount())
            amount = self._process_memory_mb()
            if amount is not None:
                from .resource_counts import host_resources

                tracker.record_host(pid, int(amount), documents, resources=host_resources(pid))
        except Exception:  # noqa: BLE001
            return

    @contextmanager
    def _close_opened_documents(self):
        before = set(self._open_documents())
        tracker = getattr(self, "standalone_memory", None)
        watch = tracker is not None and not getattr(self, "_project_pid", None) and not getattr(self, "_tracking_scope", False)
        if watch:
            tracker.observe()
            self._tracking_scope = True
        try:
            yield
        finally:
            try:
                self._unload_release_documents(self._opened_since(before))
                if watch:
                    tracker.unloaded(256)
                    self._record_standalone_unload(tracker)
            finally:
                if watch:
                    self._tracking_scope = False

    @contextmanager
    def project_part_review(self, drawing, references):
        """Open from disk once for one pinned part drawing, never reuse an existing document."""
        pid = getattr(self, "_project_pid", None)
        if (not pid or len(references) != 1 or next(iter(references)).suffix.lower() != ".sldprt"
                or self.sw._app.GetDocumentCount()):
            yield None
            return
        if self.sw._app.GetProcessID() != pid:
            raise CadError(TARGET_BUSY, "SolidWorks project host changed")
        with self._cold_saved_native(drawing, references), self._release_drawing(drawing, references, readonly=True) as ex:
            review = _PartReview(pid, drawing, next(iter(references)), ex)
            try:
                yield review
            finally:
                review.document = None

    def export_working_pdf(self, drawing, out, preload, references, *, check_corners=False, review=None):
        from .executor import OpFailed, print_note_snapshot

        def read_notes(document, graph):
            with print_note_snapshot(document):
                graph.technical_notes = document.drawing_technical_notes()
                graph.hole_notes = document.drawing_hole_notes()
                graph.title_treatment_cells = document.drawing_title_treatment_cells()
                graph.title_metadata_cells = document.drawing_title_metadata_cells()

        before = self._open_documents()
        files = {drawing, *preload, *references} | {child for children in references.values() for child in children}
        for path in files & before.keys():
            if before[path].GetSaveFlag():
                raise CadError(NATIVE_ERROR, f"SolidWorks document has unsaved changes: {path}")

        def load(path):
            with self._native_document(path) as document:
                return document.native_references(active_only=True)

        if review is not None:
            if preload or set(references) != {drawing} or drawing not in before:
                raise CadError(NATIVE_ERROR, "unexpected file set in SolidWorks part review")
            opened = review.checked(self, drawing, references[drawing])
        with self._close_opened_documents():
            for path in preload:
                with self._native_document(path):
                    pass
            with (nullcontext(opened) if review is not None else self._native_document(drawing)) as document:
                if any(path.suffix.casefold() == ".sldasm" for path in references[drawing]):
                    try:
                        graph = document.drawing_assembly_references(references)
                        output = self.export(drawing, "pdf", out)
                        after = document.drawing_assembly_references(references)
                        if after != graph or after.suppressed != graph.suppressed:
                            raise OpFailed("drawing configuration references changed during PDF export")
                        graph.bom_table_layouts, graph.circular_bom_balloons = document.drawing_bom_print_geometry()
                        graph.isometric_views = document.drawing_isometric_views()
                        read_notes(document, graph)
                        graph.pocket_floor_finishes = document.drawing_pocket_floor_finishes()
                    except OpFailed as exc:
                        raise CadError(NATIVE_ERROR, f"could not verify working assembly PDF references for {drawing.name}",
                                       hint=str(exc)) from exc
                    return output, graph
                # A single independent part needs no document switches during export.
                # Read the live references twice, even when reusing the drawing handle.
                direct = references[drawing]
                if (getattr(self, "_project_pid", None) and not preload and (drawing not in before or review is not None)
                        and len(direct) == 1 and set(references) == {drawing}
                        and next(iter(direct)).suffix.lower() == ".sldprt"):
                    def current(owner):
                        if owner != drawing or Path(document.model.GetPathName()).resolve() != drawing.resolve():
                            raise CadError(NATIVE_ERROR, f"SolidWorks drawing changed during PDF export: {drawing}")
                        return document.native_references(active_only=True)

                    def emit():
                        self._export_document(drawing, "pdf", out, opened=document)
                        return out

                    output, loaded = export_verified_pdf(drawing, references, current, emit, label="working")
                else:
                    output, loaded = export_verified_pdf(
                        drawing, references, load, lambda: self.export(drawing, "pdf", out), label="working")
                graph = DrawingReferenceReadback(loaded, {})
                graph.isometric_views = document.drawing_isometric_views()
                read_notes(document, graph)
                graph.pocket_floor_finishes = document.drawing_pocket_floor_finishes()
                graph.shaft_bore_depths = document.drawing_shaft_bore_depths()
                graph.formed_pitches = document.drawing_formed_pitches()
                if check_corners:
                    from .view_dimensions import read_corner_notes

                    try:
                        graph.corner_notes = tuple(read_corner_notes(document))
                    except (OpFailed, ValueError, TypeError, AttributeError, getattr(document.pythoncom, "com_error", OSError)) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"corner leader readback failed for {drawing.name}",
                                       hint=str(exc)) from exc
                return output, graph

    def read_drawing_bom_table_layouts(self, drawing, references):
        if not any(path.suffix.casefold() == ".sldasm" for path in references):
            return ()
        with self._cold_saved_native(drawing, references), self._native_document(drawing, close_after=True) as ex:
            return ex.drawing_bom_table_layouts()

    def read_saved_pilot_notes(self, drawing, references):
        """Read saved leader targets without borrowing an open document."""
        require_cold_export(set(self._open_documents()), {drawing, *references})
        with self._cold_saved_native(drawing, references), self._native_document(
                drawing, readonly=True, close_after=True) as ex:
            return ex.drawing_hole_notes()

    def read_drawing_bom_print_geometry(self, drawing, references):
        from .executor import OpFailed

        if not any(path.suffix.casefold() == ".sldasm" for path in references):
            return (), ()
        try:
            with self._cold_saved_native(drawing, references), self._native_document(drawing, close_after=True) as ex:
                return ex.drawing_bom_print_geometry()
        except OpFailed as exc:
            raise CadError(CHECKS_NOT_PASSED, f"could not read saved BOM print geometry for {drawing.name}", hint=str(exc)) from exc

    def drawing_pdf_sheets(self, path: Path) -> tuple[tuple[float, float], ...]:
        from .executor import native_sheet_sizes

        with self._native_document(path, close_after=True) as ex:
            return native_sheet_sizes(ex._qi(ex.model, "DrawingDoc"))

    def read_published_drawing_layout(self, drawing: Path, references: set[Path]) -> dict[str, Any]:
        with self._release_drawing(drawing, references, readonly=True) as ex:
            return self._drawing_layout(ex)

    def read_project_part_drawing(self, drawing: Path, references: set[Path]):
        return self.read_project_drawing(drawing, references)

    def read_project_drawing(self, drawing: Path, references: set[Path], *, review=None):
        """Read layout and native annotations from the same cold, read-only activation."""
        if review is None:
            saved = self._cold_saved_native(drawing, references)
            active = self._release_drawing(drawing, references, readonly=True)
        else:
            saved = nullcontext()
            active = nullcontext(review.checked(self, drawing, references))
        with saved, active as ex:
            self._observe_project_memory()
            layout = self._drawing_layout(ex)
            try:
                return layout, self._read_native_document(ex)
            except CadError:
                raise
            except Exception as exc:
                raise CadError(NATIVE_ERROR, f"SolidWorks native readback failed for {drawing}: {exc}") from exc

    @staticmethod
    def _drawing_layout(ex):
        from .executor import MM, sheet_projection

        document = ex._qi(ex.model, "DrawingDoc")
        sheets = document.GetViews() or ()
        if len(sheets) != 1:
            raise ValueError("native view layout verification requires one SolidWorks drawing sheet")
        sheet = document.GetCurrentSheet()
        properties = sheet.GetProperties2()
        projection = sheet_projection(properties)
        width, height = properties[5:7]
        return {"sheet_size_mm": [width / MM, height / MM],
                "projection": projection,
                "views": [{"name": view.Name, "outline_mm": [value / MM for value in view.GetOutline()]}
                          for view in sheets[0][1:]]}

    def retarget(self, path: Path, by_name: dict[str, Path], *, by_path: dict[Path, Path] | None = None) -> int:
        """ISldWorks.ReplaceReferencedDocument requires the stored path and a closed owner."""
        if path.suffix.upper() not in (".SLDASM", ".SLDDRW"):
            return 0
        exact = {self._reference_key(old, path.parent): dest for old, dest in by_path.items()} if by_path is not None else None
        replacements, expected = {}, set()
        for old in self.references(path, search=False) or []:
            current = self._reference_key(old, path.parent)
            new = exact.get(current) if exact is not None else by_name.get(Path(old.replace("\\", "/")).name.casefold())
            key = self._reference_key(new, path.parent) if new is not None else current
            if new is not None and key != current:
                replacements[old] = new
            expected.add(key)
        if exact is None:
            return sum(bool(self.sw.ReplaceReferencedDocument(str(path), old, str(new))) for old, new in replacements.items())
        self._replace_saved_references(path, replacements, expected)
        return len(replacements)

    @staticmethod
    def _reference_key(value: str | Path, parent: Path) -> str:
        return SolidWorksAdapter._reference_path(value, parent).as_posix().casefold()

    @staticmethod
    def _reference_path(value: str | Path, parent: Path) -> Path:
        candidate = Path(str(value).replace("\\", "/"))
        return Path(os.path.normpath(parent / candidate))

    def _replace_saved_references(self, owner: Path, replacements: dict[str, Path], expected: set[str]) -> None:
        if not replacements:
            return
        for stored, target in replacements.items():
            if not self.sw.ReplaceReferencedDocument(str(owner), stored, str(target)):
                raise CadError(NATIVE_ERROR, f"SolidWorks could not rebind {stored} in {owner}",
                               hint="确认修改的副本已关闭，并且引用源和目标来自同一模型")
        actual = {self._reference_key(ref, owner.parent) for ref in self.references(owner, search=False) or ()}
        if actual != expected:
            raise CadError(NATIVE_ERROR, f"SolidWorks saved references differ after rebinding {owner}")

    def bind_source_copies(self, copies: dict[Path, Path]) -> dict[Path, ReboundFile]:
        return self.bind_mapped_source_copies(copies, {}, require_mapped=False)

    def bind_mapped_source_copies(self, copies: dict[Path, Path], reference_map: dict[Path, Path], *,
                                  require_mapped: bool) -> dict[Path, ReboundFile]:
        native_exts = {ext.casefold() for ext in self.ext.values()}
        by_source: dict[str, Path] = {}
        for copied, source in copies.items():
            if copied.suffix.casefold() not in native_exts:
                continue
            key = self._reference_key(source, source.parent)
            if key in by_source and by_source[key] != copied:
                raise CadError(NATIVE_ERROR, f"multiple SolidWorks copies of {source}",
                               hint="从同一工程目录导入，确保每个源文件对应一个工作副本")
            by_source[key] = copied

        aliases = {}
        for stored, source in reference_map.items():
            target = by_source.get(self._reference_key(source, source.parent))
            key = self._reference_key(stored, stored.parent)
            if target is None:
                raise CadError(SPEC_INVALID, f"reference_map target is not an imported SolidWorks file: {source}")
            if stored.suffix.casefold() != target.suffix.casefold():
                raise CadError(SPEC_INVALID, f"reference_map changes the document type of {stored}")
            if (key in aliases and aliases[key] != target) or (key in by_source and by_source[key] != target):
                raise CadError(SPEC_INVALID, f"conflicting source file for saved reference {stored}")
            aliases[key] = target

        plan: dict[Path, tuple[dict[str, Path], set[str]]] = {}
        matched = set()
        owner_exts = {self.ext[kind].casefold() for kind in ("assembly", "drawing")}
        for owner, source in copies.items():
            if owner.suffix.casefold() not in owner_exts:
                continue
            replacements, expected = {}, set()
            try:
                for stored in self.references(owner, search=False) or ():
                    current = self._reference_key(stored, owner.parent)
                    original = self._reference_key(stored, source.parent)
                    target = aliases.get(original) or by_source.get(original)
                    if original in aliases:
                        matched.add(original)
                    new = self._reference_key(target, owner.parent) if target is not None else current
                    if target is not None and new != current:
                        replacements[stored] = target
                    expected.add(new)
            except Exception as exc:  # noqa: BLE001
                raise CadError(NATIVE_ERROR, f"could not read saved SolidWorks references in {owner}: {exc}") from exc
            if replacements:
                plan[owner] = replacements, expected
        if require_mapped and (missing := aliases.keys() - matched):
            raise CadError(REF_NOT_FOUND, "reference_map contains paths absent from saved SolidWorks references",
                           details={"unmatched_references": sorted(missing)})
        if not plan:
            return {}

        with TemporaryDirectory(prefix="cadmcp-sw-references-") as directory:
            backups: dict[Path, Path] = {}
            bound: dict[Path, ReboundFile] = {}
            try:
                for i, (owner, (replacements, expected)) in enumerate(plan.items()):
                    backup = Path(directory) / str(i)
                    shutil.copy2(owner, backup)
                    backups[owner] = backup
                    self._replace_saved_references(owner, replacements, expected)
                    with backup.open("rb") as before, owner.open("rb") as after:
                        bound[owner] = ReboundFile(len(replacements), hashlib.file_digest(before, "sha256").hexdigest(),
                                                   hashlib.file_digest(after, "sha256").hexdigest())
            except Exception as exc:
                for owner, backup in backups.items():
                    shutil.copy2(backup, owner)
                if isinstance(exc, CadError):
                    raise
                raise CadError(NATIVE_ERROR, f"SolidWorks could not bind copied references: {exc}") from exc
        return bound

    def prepare_release(self, staged: Path, work: Path, destination: Path,
                        source_paths: dict[str, str]) -> dict[str, dict[str, Any]]:
        mapping: dict[str, str] = {}
        for path in staged.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(staged).as_posix()
            for root in (work, staged, destination):
                mapping[self._reference_key(root / rel, root)] = rel
            if origin := source_paths.get(rel):
                mapping[self._reference_key(origin, work)] = rel

        private = tuple(self._reference_key(root, root).rstrip("/") + "/" for root in (work.parent, staged, destination))
        manifest: dict[str, dict[str, Any]] = {}
        for owner in self.native_documents(staged, ("assembly", "drawing")):
            rel = owner.relative_to(staged).as_posix()
            replacements: dict[str, Path] = {}
            expected, internal, external = set(), set(), set()
            try:
                for raw in self.references(owner, search=False) or ():
                    saved = self._reference_path(raw, (work / rel).parent)
                    key = self._reference_key(saved, work)
                    current = self._reference_key(raw, owner.parent)
                    if (inside := mapping.get(key) or mapping.get(current)) is not None:
                        internal.add(inside)
                        target = destination / inside
                    elif key.startswith(private) or current.startswith(private):
                        raise CadError(NATIVE_ERROR, f"unpackaged SolidWorks reference {raw!r} in {rel}",
                                       hint="将该依赖放入工作区并重新生成引用文档后发布")
                    else:
                        external.add(str(saved))
                        target = saved
                    target_key = self._reference_key(target, destination)
                    if current != target_key:
                        replacements[raw] = target
                    expected.add(target_key)
                entry: dict[str, Any] = {"internal": sorted(internal), "external": sorted(external),
                                         "rewritten": len(replacements)}
                if replacements:
                    with owner.open("rb") as handle:
                        entry["work_sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
                    self._replace_saved_references(owner, replacements, expected)
                    with owner.open("rb") as handle:
                        entry["sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
                manifest[rel] = entry
            except CadError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise CadError(NATIVE_ERROR, f"could not prepare SolidWorks release references in {rel}: {exc}") from exc
        return manifest

    def _unload_release_documents(self, paths):
        nodes = set(paths)
        graph = {path: {self._reference_path(ref, path.parent) for ref in self.references(path, search=False) or ()} & nodes
                 for path in sorted(nodes)}
        self.unload_generated(list(reversed(tuple(TopologicalSorter(graph).static_order()))))

    def _verify_staged_dependents(self, path, loaded, references):
        graph = {path: references}
        pending = list(references)
        while pending:
            dependency = pending.pop()
            if dependency in graph or dependency.suffix.casefold() != self.ext["assembly"].casefold():
                continue
            children = {self._reference_path(ref, dependency.parent).resolve()
                        for ref in self.references(dependency, search=False) or ()}
            graph[dependency] = children
            pending.extend(children)

        def load(owner):
            if owner == path:
                return loaded, []
            ex = self._executor()
            ex.op_open_document(str(owner), readonly=True, resolve_lightweight=True)
            return ex.native_references(active_only=True)

        verify_published_references(path, graph, load)

    def prepare_release_with_stamps(self, staged, work, destination, source_paths, stamp):
        # SOLIDWORKS needs the staged components while editing drawings. The final paths exist only after publication.
        live = self.prepare_release(staged, work, staged, source_paths)
        package = self.native_documents(staged, ("assembly", "part", "drawing"))
        working_paths = {(work / item.relative_to(staged)).resolve() for item in package}
        loaded = self._open_documents()
        working = working_paths & loaded.keys()
        for path in sorted(working):
            if loaded[path].GetSaveFlag():
                raise CadError(NATIVE_ERROR, f"SolidWorks document has unsaved changes: {path}",
                               hint="在 SolidWorks 中保存工作文件后重新发布")
        self._unload_release_documents(working)
        stamp(live)
        final = self.prepare_release(staged, work, destination, source_paths)
        if final.keys() != live.keys():
            raise CadError(NATIVE_ERROR, "SolidWorks release document set changed while stamping drawings")
        for relative, record in final.items():
            if any(record[key] != live[relative][key] for key in ("internal", "external")):
                raise CadError(NATIVE_ERROR, f"SolidWorks release dependencies changed while stamping {relative}")
            if record["rewritten"]:
                with (work / relative).open("rb") as handle:
                    record["work_sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
        return final

    @contextmanager
    def _release_drawing(self, path, references, *, readonly):
        from .executor import release_document_references

        before = set(self._open_documents())
        require_cold_export(before, {path.resolve()})
        previous_dir = self.sw.GetCurrentWorkingDirectory()
        ex = self._executor()
        try:
            if not self.sw.SetCurrentWorkingDirectory(str(path.parent)):
                raise CadError(NATIVE_ERROR, f"could not set the SolidWorks reference search directory to {path.parent}")
            ex.op_open_document(str(path), readonly=readonly, resolve_lightweight=True)
            loaded, unresolved = ex.native_references(active_only=True)
            if set(loaded) != references or unresolved:
                raise CadError(NATIVE_ERROR, f"SolidWorks staged drawing references differ for {path}: {loaded}, {unresolved}")
            self._verify_staged_dependents(path, loaded, references)
            active = self.sw.ActivateDoc3(ex.model.GetTitle(), False, self.constants.swDontRebuildActiveDoc, 0)
            if isinstance(active, tuple):
                active = active[0]
            if active is None or Path(active.GetPathName()).resolve() != path:
                raise CadError(NATIVE_ERROR, f"SolidWorks could not activate the staged drawing {path}")
            ex.model = active
            yield ex
        finally:
            try:
                # A caller may keep the context variable after leaving the
                # block. Drop both references before CloseDoc, even on error.
                active = None
                release_document_references(ex)
                self._unload_release_documents(self._opened_since(before))
            finally:
                self.sw.SetCurrentWorkingDirectory(previous_dir)

    def stamp_release_drawing(self, path, plan, references):
        from . import revision

        try:
            with self._release_drawing(path, references, readonly=False) as ex:
                ex.op_verify_plate_drawing()
                original = revision.content(ex, plan)
                original_annotations = ex.drawing_annotation_references()
                revision.stamp(ex, plan)
                revision.verify(ex, plan)
                ex.op_save_document()
            with self._release_drawing(path, references, readonly=True) as ex:
                revision.verify(ex, plan)
                annotations = ex.verify_drawing_annotation_references(original_annotations)
                if annotations["dangling"]:
                    raise CadError(NATIVE_ERROR, f"SolidWorks drawing annotations lost or changed native references while stamping {path}",
                                   hint=str(annotations["dangling_details"]))
                if revision.content(ex, plan) != original:
                    raise CadError(NATIVE_ERROR, f"SolidWorks drawing content changed while stamping {path}")
                ex.export_copy(path.parent / f"{plan.name}.pdf", "pdf")
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"SolidWorks could not stamp release metadata on {path}: {exc}") from exc

    def read_released_isometric_views(self, path: Path, references: set[Path]) -> tuple[dict, ...]:
        with self._release_drawing(path, references, readonly=True) as ex:
            return ex.drawing_isometric_views()

    def export_regenerated_drawing(self, path, out, references):
        from . import revision

        with self._release_drawing(path, references[path], readonly=True) as ex:
            before = revision.content(ex, None)
            annotations = ex.drawing_annotation_references()
            if not ex.model.Extension.Rebuild(ex._k("swForceRebuildAll", 2)):
                raise CadError(CHECKS_NOT_PASSED, f"SolidWorks could not regenerate all drawing views in {path.name}")
            after = ex.verify_drawing_annotation_references(annotations)
            if after["dangling"]:
                raise CadError(CHECKS_NOT_PASSED, f"drawing annotations changed after regeneration for {path.name}",
                               hint=str(after["dangling_details"]))
            if revision.content(ex, None) != before:
                raise CadError(CHECKS_NOT_PASSED, f"saved drawing content changed after regeneration for {path.name}")
            loaded, unresolved = ex.native_references(active_only=True)
            if set(loaded) != references[path] or unresolved:
                raise CadError(CHECKS_NOT_PASSED, f"drawing references changed after regeneration for {path.name}")
            self._verify_staged_dependents(path, loaded, references[path])
            ex.export_copy(out, "pdf")
        return out

    def open(self, path: Path, readonly: bool) -> dict[str, Any]:
        c = self.constants
        ext = path.suffix.upper()
        dt = {".SLDPRT": c.swDocPART, ".SLDASM": c.swDocASSEMBLY, ".SLDDRW": c.swDocDRAWING}[ext]
        opts = c.swOpenDocOptions_Silent | (c.swOpenDocOptions_ReadOnly if readonly else 0)
        doc = self.sw.OpenDoc6(str(path), dt, opts, "", 0, 0)
        if isinstance(doc, tuple):
            doc, *_ = doc
        if doc is None:
            raise CadError(NATIVE_ERROR, f"OpenDoc6 failed for {path}")
        return {"kind": {".SLDPRT": "part", ".SLDASM": "assembly", ".SLDDRW": "drawing"}[ext], "name": doc.GetTitle()}

    @contextmanager
    def _native_document(self, path: Path, *, close_after: bool = False, configuration: str | None = None,
                         readonly: bool = True, resolve_lightweight: bool = True):
        ex = self._executor()
        previous_dir = self.sw.GetCurrentWorkingDirectory()
        close_on_exit = False
        try:
            if not self.sw.SetCurrentWorkingDirectory(str(path.parent.resolve())):
                raise ValueError(f"could not set the reference search directory to {path.parent}")
            # Only a newly opened, read-only assembly in our own capped process
            # may change lightweight loading states in memory.
            isolated = resolve_lightweight and readonly and path.suffix.lower() == ".sldasm" and self._memory_budget is not None
            already_open = not (close_after or isolated) or self.sw.GetOpenDocumentByName(str(path)) is not None
            options = {"configuration": configuration} if configuration is not None else {}
            ex.op_open_document(str(path), readonly=readonly, resolve_lightweight=resolve_lightweight, **options)
            self._observe_project_memory()
            opened = ex.model.GetPathName()
            if not opened or Path(opened).resolve() != path.resolve():
                raise ValueError(f"opened a different document: {opened!r}")
            close_on_exit = close_after and not already_open
            if isolated and not already_open:
                ex.isolated_readonly_assembly = True
            yield ex
        except CadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"SolidWorks native readback failed for {path}: {exc}") from exc
        finally:
            try:
                if close_on_exit:
                    self._observe_project_memory()
                    ex.op_close_document()
            finally:
                from .executor import release_document_references

                release_document_references(ex)
                self.sw.SetCurrentWorkingDirectory(previous_dir)

    def read_native(self, path: Path) -> dict[str, Any]:
        # Reading a drawing also loads its assembly and parts. Leaving those
        # copies open can make the next saved-file verification see dirty documents.
        with self._close_opened_documents(), self._native_document(path) as ex:
            return self._read_native_document(ex)

    def learn_survey(self, path: Path, *, require_standalone_part: bool = False):
        """只读打开一次：inspect（特征、尺寸、属性、材料、质量、组件）+ 原生回读 + 图纸页/视图/公差，然后关掉。"""
        from .learn import annular_measurements, drawing_extras

        self._recycle_if_needed()
        self._builds += 1
        inspect = native = extras = None
        errors = []
        with self._close_opened_documents(), self._native_document(path.resolve(), close_after=True) as ex:
            if require_standalone_part and (
                ex.model.GetType() != self.constants.swDocPART
                or ex.model.Extension.ListExternalFileReferencesCount() != 0
                or ex.model.ListAuxiliaryExternalFileReferencesCount() != 0
            ):
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} requires readback in its original reference directory")
            assembly_references = None
            if path.suffix.upper() == ".SLDASM":
                try:
                    assembly_references = ex.native_references(active_only=True)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"active assembly references: {type(exc).__name__}: {exc}")
            try:
                ex.op_inspect()
                inspect = ex.readback["inspect"][-1]
            except Exception as exc:  # noqa: BLE001
                errors.append(f"inspect: {type(exc).__name__}: {exc}")
            try:
                options = {"assembly_references": assembly_references} if assembly_references is not None else {}
                native = self._read_native_document(ex, **options)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"read_native: {type(exc).__name__}: {exc}")
            if inspect and inspect["kind"] == "assembly" and not inspect["components"]:
                saved = self.sw.GetDocumentDependencies2(str(ex.saved_path), False, False, False) or ()
                if saved:
                    raise CadError(CHECKS_NOT_PASSED, f"{path.name} has saved references but no readable assembly occurrences")
                if native is not None:
                    native["verified_empty_assembly"] = True
            if path.suffix.upper() == ".SLDPRT" and native and native.get("kind") == "part":
                try:
                    if measurement := annular_measurements(ex):
                        extras = {"annular_measurements": measurement}
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"annular_measurements: {type(exc).__name__}: {exc}")
            if path.suffix.upper() == ".SLDDRW":
                try:
                    extras = drawing_extras(ex)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"drawing_extras: {type(exc).__name__}: {exc}")
        return inspect, native, extras, errors

    def shaft_revision_edits(self, part, native):
        from .shaft import BORE_DIM, PROFILE, SOLID_EPS, controlled_shaft

        steps, controls = native.get("shaft_steps", ()), native.get("shaft_controls", {})
        bore = native.get("shaft_bore_mm")
        if (not controlled_shaft(part) or len(steps) != len(part.shaft_steps)
                or bool(part.shaft_bores) != (bore is not None)):
            return None
        commands = []
        for index, ((length, diameter), (old_length, old_diameter)) in enumerate(zip(part.shaft_steps, steps, strict=True), 1):
            commands.extend(((f"ShaftL{index}@{PROFILE}", old_length, length),
                             (f"ShaftR{index}@{PROFILE}", old_diameter / 2, diameter / 2)))
        if part.shaft_bores:
            commands.append((BORE_DIM, bore, part.shaft_bores[0]["d"]))
        if any(not controls.get(name) for name, _, _ in commands):
            return None
        return [{"op": "set_dimension", "name": controls[name], "value": value}
                for name, before, value in commands if not math.isclose(before, value, rel_tol=0, abs_tol=SOLID_EPS)]

    @staticmethod
    def _read_native_document(ex, *, assembly_references=None) -> dict[str, Any]:
        options = {"assembly_references": assembly_references} if assembly_references is not None else {}
        result = ex.read_native_document(include_dimension_targets=True, include_note_identity=True, **options)
        if result["kind"] == "drawing":
            from . import revision

            result.update(revision.read(ex))
            if result.get("native_bom", {}).get("balloons"):
                from .bom_balloon_repair import locations

                result["native_bom_balloon_locations"] = locations(ex, ex._qi(ex.model, "DrawingDoc"))
            precision = ex.drawing_annotation_references(precision_only=True)
            result["tolerance_frames"] = [row for row in precision if row["kind"] == "gtol"]
            result["datum_tags"] = [row for row in precision if row["kind"] == "datum"]
            result["surface_finishes"] = [row for row in precision if row["kind"] == "surface_finish"]
        return result

    @contextmanager
    def _cold_saved_native(self, path: Path, expected_references: set[Path]):
        saved = self.sw.GetDocumentDependencies2(str(path), False, False, False) or ()
        references = {self._reference_key(ref, path.parent) for ref in saved[1::2]}
        if len(saved) % 2 or references != {self._reference_key(ref, path.parent) for ref in expected_references}:
            raise CadError(CHECKS_NOT_PASSED, f"saved SolidWorks references differ from the delivery for {path}")
        with self._close_opened_documents():
            yield

    def read_cold_native(self, path: Path, expected_references: set[Path]) -> dict[str, Any]:
        with self._cold_saved_native(path, expected_references):
            result = self.read_native(path)
            if result["kind"] == "assembly":
                result["assembly_state"] = self._read_delivery_assembly_state(path)
            return result

    def assembly_occurrences(self, native):
        from .executor import MM

        occurrences = []
        for native_id, name, file, config, suppression, data, fixed in native["assembly_state"]["occurrences"]:
            transform = None
            if data:
                if not math.isclose(data[12], 1, rel_tol=0, abs_tol=1e-6):
                    raise ValueError(f"unexpected SolidWorks occurrence scale for {name}")
                transform = [[data[j * 3 + i] for j in range(3)] + [data[9 + i] / MM] for i in range(3)]
                transform.append([0., 0., 0., 1.])
            occurrences.append(NativeOccurrence(native_id, Path(file).stem, (name, file, config, suppression, fixed), transform))
        return occurrences

    def match_drawing_length_targets(self, path: Path, references: set[Path],
                                     changed: dict[str, tuple[list[str], list[str]]]) -> set[str]:
        if len(references) != 1:
            raise ValueError(f"could not identify the registered SolidWorks drawing model for {path}")
        model, = references
        owners = {"drawing": "", "model": str(model)}
        with self._cold_saved_native(path, references), self._native_document(path) as ex:
            loaded, unresolved = ex.native_references(active_only=True)
            if unresolved or set(loaded) != references:
                raise ValueError(f"could not compare attachment identities in the registered drawing and model for {path}")

            def same_target(before, after):
                return self._same_portable_drawing_target(ex, owners, before, after)

            return {ref for ref, (before, after) in changed.items()
                    if compare_annotation_targets(before, after, same_target) == (len(before), None)}

    @staticmethod
    def _same_portable_drawing_target(ex, owners, before, after):
        old_owner, old_token = json.loads(before)
        new_owner, new_token = json.loads(after)
        if old_owner != new_owner:
            return False
        owner = owners[new_owner]
        return ex._same_annotation_target(json.dumps([owner, old_token]), json.dumps([owner, new_token]))

    def read_cold_tolerance_drawing(self, path: Path, expected_references: set[Path],
                                    baseline: list[dict] | None = None) -> dict[str, Any]:
        if len(expected_references) != 1:
            raise CadError(CHECKS_NOT_PASSED, f"could not identify the registered SolidWorks drawing model for {path}")
        model, = expected_references
        model_key = self._reference_key(model, path.parent)
        owners = {"drawing": "", "model": str(model)}

        def portable_target(target: str | None) -> str | None:
            if target is None:
                return None
            owner, token = json.loads(target)
            if owner and self._reference_key(owner, path.parent) != model_key:
                raise ValueError("tolerance attachment is outside its registered SolidWorks drawing and model")
            return json.dumps(["model" if owner else "drawing", token])

        with self._cold_saved_native(path, expected_references), self._native_document(path) as ex:
            result = self._read_native_document(ex)
            if result.get("tolerance_frames") is None:
                return result
            for field in ("tolerance_frames", "datum_tags", "surface_finishes"):
                if field in result:
                    result[field] = [{**row, "targets": [portable_target(target) for target in row["targets"]]}
                                     if "targets" in row else row for row in result[field]]
            if baseline is not None:
                def same_target(before: str, after: str) -> bool | None:
                    return self._same_portable_drawing_target(ex, owners, before, after)

                rows = precision_annotations(result, baseline=baseline)
                result["tolerance_reference_comparison"] = annotation_reference_report(rows, baseline, same_target=same_target)
            return result

    def _read_delivery_assembly_state(self, path):
        with self._native_document(path) as ex:
            occurrences, features, mates = self._assembly_content(ex, include_fixed=True)
            return {"occurrences": occurrences, "features": features, "constraints": mates}

    def read_mounting_bores(self, path, expected):
        from .hole_faces import read_occurrence_bores

        return self._read_saved_part_faces(path, expected, read_occurrence_bores)

    def read_drawing_views(self, path, model, components):
        from .structure import read_drawing_views

        self.require_idle_readback()
        with self._close_opened_documents(), self._native_document(path, readonly=True, close_after=True) as ex:
            result = read_drawing_views(ex, model, components)
        self.require_idle_readback()
        return result

    def read_assembly_structure(self, path, allowed, *, solid_bounds=False):
        from .structure import read_loaded_structure

        require_cold_export(set(self._open_documents()), {path, *allowed})
        with self._close_opened_documents(), self._native_document(path, close_after=True) as ex:
            return read_loaded_structure(ex, path, allowed, solid_bounds=solid_bounds)

    def read_saved_configuration(self, path: Path, allowed: set[Path], *,
                                 configuration: str | None = None) -> dict[str, Any]:
        """Observe only the top level, without changing any configuration or suppression state."""
        from .structure import read_saved_configuration

        if path.suffix.lower() != ".sldasm" or not path.is_file():
            raise CadError(CHECKS_NOT_PASSED, "expected a saved assembly")
        if configuration is not None and (not isinstance(configuration, str) or not configuration.strip()):
            raise CadError(CHECKS_NOT_PASSED, "expected a named assembly configuration")
        path = path.resolve()
        allowed = {p.resolve() for p in allowed} - {path}
        pinned = getattr(self, "_project_pid", None)
        with nullcontext(pinned) if pinned is not None else self.single_project() as pid:
            if not pid or self.sw is None or self.sw._app.GetProcessID() != pid:
                raise CadError(TARGET_BUSY, "SolidWorks configuration read requires the pinned host")
            self.require_idle_readback("saved configuration read")
            with self._close_opened_documents(), self._native_document(
                path, readonly=True, close_after=True, configuration=configuration, resolve_lightweight=False
            ) as ex:
                if set(self._open_documents()) - allowed - {path}:
                    raise CadError(CHECKS_NOT_PASSED, "assembly loaded a document outside its registered references")
                try:
                    report = read_saved_configuration(ex, path, allowed, configuration)
                except ValueError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"unverified assembly configuration: {exc}") from exc
            self.require_idle_readback("completing saved configuration read")
            if self.sw is None or self.sw._app.GetProcessID() != pid:
                raise CadError(TARGET_BUSY, "SolidWorks configuration host changed")
            return report

    def capture_assembly_trial(self, path, allowed, *, solid_bounds=False):
        from .structure import capture_loaded_trial

        require_cold_export(set(self._open_documents()), {path, *allowed})
        with self._close_opened_documents(), self._native_document(path, readonly=True, close_after=True) as ex:
            return capture_loaded_trial(ex, path, allowed, solid_bounds=solid_bounds)

    def read_support(self, path, parts):
        from .support import read_loaded_support

        require_cold_export(set(self._open_documents()), {path, *parts})
        with self._close_opened_documents(), self._native_document(path, readonly=True, close_after=True) as ex:
            return read_loaded_support(ex, parts)

    def read_insert_faces(self, path, expected):
        from .hole_faces import read_occurrence_insert_faces

        return self._read_saved_part_faces(path, expected, read_occurrence_insert_faces)

    def read_shoulder_faces(self, path, expected):
        from .hole_faces import read_occurrence_shoulder_faces

        return self._read_saved_part_faces(path, expected, read_occurrence_shoulder_faces)

    def read_groove_faces(self, path, expected):
        from .hole_faces import read_occurrence_groove_faces

        return self._read_saved_part_faces(path, expected, read_occurrence_groove_faces)

    def read_port_faces(self, path, expected):
        from .hole_faces import read_occurrence_port_faces

        return self._read_saved_part_faces(path, expected, read_occurrence_port_faces)

    def _read_saved_part_faces(self, path, expected, read_occurrence):
        from .executor import _assembly_transform_data

        require_cold_export(set(self._open_documents()), {path, *(row[0] for row in expected.values())})
        with self._close_opened_documents(), self._native_document(path, close_after=True) as ex:
            top = ex._qi(ex.model, "AssemblyDoc").GetComponents(True) or ()
            components = [ex._qi(raw, "Component2") for raw in top]
            active = [c for c in components if not c.IsSuppressed()]
            parts, used = {}, set()
            for key, (file, pose, configuration) in expected.items():
                target = _assembly_transform_data(pose)
                matches = [c for c in active if Path(c.GetPathName()).resolve() == file
                           and ex._matches_assembly_transform(c, target)
                           and (configuration is None or c.ReferencedConfiguration == configuration)]
                if len(matches) != 1 or matches[0].Name2 in used:
                    raise ValueError(f"cannot uniquely identify saved occurrence {key} of {file.name}")
                row = read_occurrence(ex, matches[0])
                if Path(row["file"]).resolve() != file:
                    raise ValueError(f"wrong loaded file for mounting occurrence {key}")
                used.add(row["instance"])
                parts[key] = row
            return parts

    def measure_screw_geometry(self, path, configuration):
        from .screw_measurement import measure

        return measure(self, path, configuration)

    def measure_screw_gauges(self, path, references):
        from .gauge_measurement import measure

        self.require_cold_external_references({path, *references})
        with self._cold_saved_native(path, references), self._native_document(path, readonly=True) as ex:
            return measure(ex, references)

    def measure_interference(self, path):
        if path.suffix.upper() != self.ext["assembly"]:
            return None
        with self._close_opened_documents(), self._native_document(path) as ex:
            references, unresolved = ex.native_references(active_only=True, top_level_only=False)
            if unresolved:
                raise ValueError(f"SolidWorks could not resolve active assembly references: {unresolved}")
            return {**ex.measure_interferences(locate=True), "file": str(path.resolve()), "references": sorted(map(str, references))}

    def read_assembly_bom(self, path, references):
        from . import bom

        with self._close_opened_documents(), self._native_document(path) as ex:
            return bom.read(ex, path, references)

    def cylinder_inventory(self, source: Path, configuration: str):
        from .cylinder_poses import _read, _solids

        self.require_idle_readback("cylinder inventory")
        with self._close_opened_documents(), self._native_document(
                source, readonly=True, configuration=configuration) as ex:
            return _read(ex, _solids(ex, configuration))

    def build_trial_cylinder(self, source: Path, destination: Path, request, offset_mm):
        from .cylinder_poses import build_cylinder_pose

        self.require_idle_readback("cylinder pose")
        return build_cylinder_pose(self, source, destination, request, offset_mm)

    def build_trial_rail(self, source: Path, destination: Path, plan):
        from .rail_crop import build_trial_rail

        self.require_idle_readback("trial rail")
        return build_trial_rail(self, source, destination, plan)

    def build_contact_drive(self, source: Path, destination: Path, plan):
        from .jaw_poses import build_contact_drive

        self.require_idle_readback("gripper translation")
        return build_contact_drive(self, source, destination, plan)

    def import_step_part(self, source: Path, dest: Path, properties: dict[str, str]):
        from .step_part import import_step_part

        return import_step_part(self, source, dest, properties)

    def read_component_source(self, path: Path, source: str, *, references: dict[Path, set[Path]] | None = None) -> SourceInfo:
        from .bom import _metadata
        from .design_references import require_self_contained
        from .executor import MM, OpFailed
        from .plate import _exact_box
        from .workspace_subassembly import read_members, solid_bounds

        is_assembly = path.suffix.casefold() == self.ext["assembly"].casefold()
        if is_assembly and references is None:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} requires a verified workspace assembly reference graph")
        if not is_assembly and path.suffix.casefold() != self.ext["part"].casefold():
            raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks file: components require a saved SLDPRT or SLDASM")
        self._recycle_if_needed()
        self.prepare_edit_measurement([path])
        with self._close_opened_documents(), self._native_document(path, close_after=True) as ex:
            model = ex.model
            require_self_contained(ex, model, path)
            configuration = model.ConfigurationManager.ActiveConfiguration.Name
            if not configuration:
                raise OpFailed("missing active component configuration")
            metadata, mass = _metadata(model, configuration)
            if mass is None or mass <= 0:
                raise OpFailed("component has no measurable mass")
            members, saved_references, reference_sha256, library_material = [], {}, {}, ()
            if is_assembly:
                dependencies = set().union(*references.values())
                reference_sha256 = {str(file): _digest(file).hex() for file in sorted(dependencies)}
                _, unresolved = ex.native_references(active_only=True, top_level_only=False)
                if unresolved:
                    raise OpFailed(f"unresolved SolidWorks components: {unresolved}")
                children = ex._qi(model, "AssemblyDoc").GetComponents(True)
                members, leaves = read_members(ex, path, children, references)
                bounds = solid_bounds(ex, leaves)
                saved_references = {"" if owner == path else str(owner): tuple(sorted(map(str, files)))
                                    for owner, files in references.items()}
                if any(_digest(file).hex() != reference_sha256[str(file)] for file in dependencies):
                    raise OpFailed(f"a native dependency of {path.name} changed during measurement")
            else:
                part = ex._qi(model, "PartDoc")
                bodies = part.GetBodies2(ex._k("swSolidBody", 0), True) or ()
                if not bodies:
                    raise OpFailed("component has no visible solid body")
                boxes = [_exact_box(ex, body) for body in bodies]
                bounds = [(min(box[i] for box in boxes) / MM, max(box[i + 3] for box in boxes) / MM) for i in range(3)]
                library_material = part.GetMaterialPropertyName2(configuration, "") or ()
            if not all(math.isfinite(lo) and math.isfinite(hi) and lo < hi for lo, hi in bounds):
                raise OpFailed("component has invalid solid bounds")
            refs = {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.), auto=True)}
            feature = model.FirstFeature()
            while feature is not None:
                if feature.GetTypeName2() == "CoordSys" and not any(feature.IsSuppressed2(ex._k("swThisConfiguration", 1), None)):
                    name = str(feature.Name)
                    definition = ex._qi(feature.GetDefinition(), "CoordinateSystemFeatureData")
                    refs[name] = _native_coordinate_ref(name, definition)
                feature = feature.GetNextFeature()
            category = metadata.get("cadmcpbomkind", "").casefold()
            material = metadata.get("material", "").strip() or next(iter(library_material), "")
            kind = "assembly" if is_assembly else category if category in {"part", "standard", "purchased"} else "native_part"
            return SourceInfo(source, kind,
                              metadata.get("partno", "").strip() or f"{path.stem} [{configuration}]",
                              metadata.get("description", "").strip() or path.stem, material or None,
                              mass, Box(*(value for pair in bounds for value in pair)), refs,
                              model=metadata.get("specification"),
                              properties={"surface_treatment": metadata.get("surfacetreatment", ""),
                                          "vendor": metadata.get("vendor", "")}, native_configuration=configuration,
                              native_members=members, native_references=saved_references,
                              native_reference_sha256=reference_sha256)

    @contextmanager
    def _drawing_bom_documents(self, drawing, assembly, *, required_configuration=None):
        with self._close_opened_documents(), self._native_document(assembly) as model:
            if required_configuration is not None and model.model.ConfigurationManager.ActiveConfiguration.Name != required_configuration:
                raise CadError(CHECKS_NOT_PASSED, "saved assembly configuration differs from the printed configuration")
            _, unresolved = model.native_references(active_only=True, top_level_only=False)
            if unresolved:
                raise CadError(CHECKS_NOT_PASSED, f"SolidWorks could not resolve BOM components: {unresolved}")
            with self._native_document(drawing) as ex:
                refs, unresolved = ex.native_references(active_only=True)
                if set(refs) != {assembly} or unresolved:
                    raise CadError(CHECKS_NOT_PASSED, "drawing does not reference the selected saved assembly")
                yield model, ex

    def read_drawing_bom(self, drawing, assembly, configuration):
        from . import bom

        with self._drawing_bom_documents(drawing, assembly) as (_, ex):
            return bom.read_drawing(ex, assembly, configuration)

    def read_snapshot_bom(self, drawing: Path, assembly: Path, *, configuration: str):
        """Read a cold, single-sheet trial drawing against its saved fixed assembly."""
        from . import bom
        from .executor import OpFailed

        if not isinstance(configuration, str) or not configuration.strip():
            raise CadError(CHECKS_NOT_PASSED, "expected a verified assembly print configuration")
        drawing, assembly = drawing.resolve(), assembly.resolve()
        before = set(self._open_documents())
        require_cold_export(before, {drawing, assembly})
        with self._drawing_bom_documents(drawing, assembly, required_configuration=configuration) as (model, ex):
            try:
                rows = bom.read_snapshot(ex, assembly, model.model, configuration)
            except (OpFailed, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"Unverified snapshot BOM: {exc}") from exc
            require_cold_export(before, {row.file for row in rows})
            return rows

    def prepare_edit_measurement(self, paths):
        self._require_saved_measurement_documents(paths, self._open_documents())
        self.unload_generated(paths)

    @staticmethod
    def _require_saved_measurement_documents(paths, loaded, *, operation="原生干涉检查"):
        for path in paths:
            if (doc := loaded.get(path)) is not None and doc.GetSaveFlag():
                raise CadError(CHECKS_NOT_PASSED, f"SolidWorks document has unsaved changes: {path}",
                               hint=f"保存工作文件后再进行{operation}")

    def require_idle_pair_session(self):
        self.require_idle_readback("pair capture")

    def require_idle_readback(self, operation="drawing view readback"):
        # Untitled documents have no pathname and are absent from _open_documents().
        if self.sw.GetDocumentCount() != 0 or self.sw.GetDocuments():
            raise CadError(TARGET_BUSY, f"{operation} requires an idle SolidWorks session")

    def measure_pair_regions(self, path, pair):
        from .interference_check import read_pair

        self.require_idle_pair_session()
        with self._close_opened_documents(), self._native_document(path, readonly=True) as ex:
            refs, unresolved = ex.native_references(active_only=True, top_level_only=False)
            if unresolved:
                raise CadError(CHECKS_NOT_PASSED, "unresolved assembly references for pair capture")
            try:
                rows = read_pair(ex, pair, set(refs))
                result = ex.measure_interferences(locate=True)
                if rows != read_pair(ex, pair, set(refs)):
                    raise ValueError("pair changed during measurement")
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
            return dict(result, file=str(path.resolve()), references=sorted(map(str, refs)), pair_tree=rows)

    def measure_volume_probe(self, path, pair):
        from .interference_check import probe_volume

        if self._open_documents():
            raise CadError(TARGET_BUSY, "volume probe requires an idle SolidWorks session")
        with self._close_opened_documents(), self._native_document(path, readonly=True) as ex:
            refs, unresolved = ex.native_references(active_only=True, top_level_only=False)
            if unresolved:
                raise CadError(CHECKS_NOT_PASSED, "unresolved volume probe components")
            result = ex.measure_interferences(locate=True)
            try:
                result["volume_probe"] = probe_volume(ex, pair, result)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
            return dict(result, file=str(path.resolve()), references=sorted(map(str, refs)))

    def measure_slot_observation(self, path):
        from .slot_observation import measure

        if self._open_documents():
            raise CadError(TARGET_BUSY, "slot observation requires an idle SolidWorks session")
        with self._close_opened_documents(), self._native_document(path, readonly=True) as ex:
            refs, unresolved = ex.native_references(active_only=True, top_level_only=False)
            if unresolved:
                raise CadError(CHECKS_NOT_PASSED, "unresolved slot assembly components")
            return measure(ex, path, refs)

    def measure_edit_interference(self, path, preload):
        before = self._open_documents()
        self._require_saved_measurement_documents([path, *preload], before)
        with self._close_opened_documents(), self._preloaded(preload):
            try:
                result = self.measure_interference(path)
                self._require_saved_measurement_documents([path, *map(Path, result["references"])], before)
                return result
            finally:
                if path not in before:
                    self.unload_generated([path])

    def capture_plate_dependent(self, path, *, resizing=False):
        from .compile import SW_VIEW
        from .plate_drawing import assembly_drawing_content, thickness_layout

        with self._close_opened_documents(), self._native_document(path) as ex:
            # The resize proof is compared with an independent saved drawing read.
            # Capture the same native dimension attachments in both readbacks.
            report = ex.read_native_document(include_dimension_targets=True) if resizing else ex.read_native_document()
            if report["kind"] == "drawing":
                bom = report.get("native_bom")
                if bom and any(not balloon["occurrences"] for balloon in bom["balloons"]):
                    raise ValueError(f"SolidWorks drawing {path.name} has a BOM balloon without an attached occurrence")
                precision = ex.drawing_annotation_references(precision_only=True)
                report["tolerance_frames"] = [row for row in precision if row["kind"] == "gtol"]
                report["datum_tags"] = [row for row in precision if row["kind"] == "datum"]
                report["surface_finishes"] = [row for row in precision if row["kind"] == "surface_finish"]
                if resizing:
                    report["drawing_weight"] = ex.model.Extension.CustomPropertyManager("").Get6("Weight", False)[2]
                    report["plate_layout"] = thickness_layout(ex, SW_VIEW)
                return PlateDependentSnapshot(report, (assembly_drawing_content(ex, resizing=resizing), bom))

            return PlateDependentSnapshot(report, self._assembly_content(ex))

    @staticmethod
    def _assembly_content(ex, *, include_fixed=False):
        assembly = ex._qi(ex.model, "AssemblyDoc")
        components = []
        for comp in assembly.GetComponents(True) or ():
            suppression = int(comp.GetSuppression2())
            active = suppression != ex._k("swComponentSuppressed", 0)
            transform = ()
            if active:
                data = comp.Transform2.ArrayData
                if len(data) < 13 or not all(math.isfinite(float(value)) for value in data[:13]):
                    raise ValueError(f"invalid SolidWorks component placement for {comp.Name2}")
                transform = tuple(round(float(value), 9) for value in data[:13])
            occurrence = (int(comp.GetID()), str(comp.Name2), Path(comp.GetPathName()).name.casefold(),
                          str(comp.ReferencedConfiguration), suppression, transform)
            components.append((*occurrence, bool(comp.IsFixed()) if active else None) if include_fixed else occurrence)
        features, mates = [], []
        feature = ex.model.FirstFeature()
        while feature is not None:
            kind = feature.GetTypeName2()
            if kind == "MateGroup":
                mate = feature.GetFirstSubFeature()
                while mate is not None:
                    mates.append((mate.GetID(), mate.Name, mate.GetTypeName2(), bool(mate.IsSuppressed())))
                    mate = mate.GetNextSubFeature()
            features.append((feature.GetID(), feature.Name, kind, bool(feature.IsSuppressed())))
            feature = feature.GetNextFeature()
        return sorted(components), features, mates

    def regenerate(self, path: Path) -> dict[str, Any]:
        """打开文档 → ForceRebuild3 → 遍历特征 GetErrorCode2；返回 {status, errors, warnings}（与 Creo/mock 一致）。"""
        from ..native import NativeOp
        with self._close_opened_documents():
            ex, res = self._edit_run(path, [NativeOp("rebuild", {"force": True}), NativeOp("collect_feature_errors", {})],
                                     "regen")
        fe, fw = ex.readback.get("feature_errors", []), ex.readback.get("feature_warnings", [])
        errors = [f"{e['feature']}: error {e['code']}" for e in fe]
        warnings = [f"{w['feature']}: warning {w['code']}" for w in fw]
        if res["status"] == "errors" and not errors:  # 打开/重建本身失败
            failed = [r for r in res["log"] if not r["ok"]]
            errors = [f"{r['op']}: {r['error']}" for r in failed[-1:]]
        status = "errors" if errors else ("warnings" if warnings else "ok")
        return {"status": status, "errors": errors, "warnings": warnings,
                "oplog": str(path.parent / f"{path.stem}.regen.oplog.json")}

    def export(self, path: Path, fmt: str, out: Path) -> Path:
        self._export_document(path, fmt, out)
        return out

    def export_contact_step(self, path: Path, configuration: str, out: Path):
        self._capture_step(path, configuration, out, inspect_part=False)

    def capture_resize_part(self, path: Path, configuration: str, out: Path):
        """Read the controls, physical measurements and shape from one cold open."""
        if self.saved_model_links(path):
            raise CadError(CHECKS_NOT_PASSED, f"resize requires an independent part: {path.name}")
        return self._capture_step(path, configuration, out, inspect_part=True)

    def _capture_step(self, path, configuration, out, *, inspect_part):
        self.require_idle_readback("contact geometry")
        # A contact solid must come from the occurrence's referenced configuration.
        # Resize inspection still starts with the saved active configuration.
        with self._close_opened_documents(), self._native_document(
            path, close_after=True, configuration=None if inspect_part else configuration
        ) as ex:
            def verify():
                if ex.model.ConfigurationManager.ActiveConfiguration.Name != configuration or ex.model.GetSaveFlag():
                    raise CadError(CHECKS_NOT_PASSED, f"unsaved or wrong contact configuration: {path.name}")

            verify()
            if inspect_part:
                if (ex.model.GetType() != self.constants.swDocPART
                        or ex.model.Extension.ListExternalFileReferencesCount() != 0
                        or ex.model.ListAuxiliaryExternalFileReferencesCount() != 0):
                    raise CadError(CHECKS_NOT_PASSED, "standalone part required for resize")
                ex.op_inspect()
                verify()
            self._export_document(path, "step", out, opened=ex)
            verify()
            if inspect_part:
                return dict(ex.readback["inspect"][-1], source="cad")

    def export_with_view_dimensions(self, path: Path, out: Path, selected):
        # A PDF of a dirty resident document cannot be tied to its on-disk hash.
        dirty = {p for p, doc in self._open_documents().items() if doc.GetSaveFlag()}
        with self._close_opened_documents():
            result = self._export_document(path, "pdf", out, selected)
            if path in dirty or any(Path(v["model"]).resolve() in dirty for v in result["views"]):
                raise CadError(CHECKS_NOT_PASSED, "drawing or selected model has unsaved changes")
            return result

    def _export_document(self, path: Path, fmt: str, out: Path, selected=None, *, opened=None):
        from ...pdf_delivery import ShaftBoreDepthPrintError, TitleMetadataPrintError
        from .executor import OpFailed

        fmt = fmt.lower()
        types = {"step": {".SLDPRT", ".SLDASM"}, "pdf": {".SLDDRW"}, "dxf": {".SLDDRW", ".SLDPRT"}}
        if path.suffix.upper() not in types.get(fmt, set()):
            raise CadError(CAPABILITY_UNSUPPORTED, f"SolidWorks export {fmt!r} for {path.suffix} is unsupported")
        if not path.is_file():
            raise CadError(DOC_NOT_FOUND, f"{path} not found")
        if opened is not None and not getattr(self, "_project_pid", None):
            raise CadError(TARGET_BUSY, "reusing an open drawing requires a pinned SolidWorks project")
        self._recycle_if_needed()
        ex = opened if opened is not None else self._executor()
        already_open = self.sw.GetOpenDocumentByName(str(path)) is not None
        opened_title = None
        try:
            if opened is None:
                ex.op_open_document(str(path), readonly=True)
            elif not already_open:
                raise OpFailed(f"SolidWorks drawing is no longer open: {path}")
            if Path(ex.model.GetPathName()).resolve() != path.resolve():
                raise OpFailed(f"SolidWorks opened a different document for {path}")
            if not already_open:
                opened_title = ex.model.GetTitle()
            if path.suffix.upper() == ".SLDDRW":
                ex.op_verify_shaft_drawing()
                ex.op_verify_plate_drawing()
            if selected is not None:
                from .view_dimensions import read

                evidence = read(ex, selected)
            ex.export_copy(out, fmt)
            if selected is not None:
                return evidence
        except TitleMetadataPrintError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"PDF for {path.name} has {exc}",
                           details={"title_metadata_print_checks": exc.checks}) from exc
        except ShaftBoreDepthPrintError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"PDF for {path.name} has {exc}",
                           details={"shaft_bore_depth_print_checks": exc.checks}) from exc
        except OpFailed as exc:
            raise CadError(NATIVE_ERROR, str(exc)) from exc
        finally:
            # Closing the scratch flat-pattern drawing can unload the part and invalidate
            # its COM handle. Retain the title while the requested document is open.
            if opened_title is not None:
                self.sw.CloseDoc(opened_title)

    def export_published(self, path: Path, fmt: str, out: Path, release: Path,
                         references: dict[Path, set[Path]]) -> Path:
        from ...pdf_delivery import (HoleNotePrintError, PocketFloorPrintError, TechnicalNotePrintError, TitleTreatmentPrintError,
                                     verify_hole_note_print, verify_pocket_floor_finish_print, verify_technical_note_print,
                                     verify_title_treatment_print)

        previous_dir = self.sw.GetCurrentWorkingDirectory()
        before = set(self._open_documents())
        files = published_export_files(path, release, references, include_external=True)
        require_cold_export(before, files)

        drawing = None

        def load(document):
            nonlocal drawing
            ex = self._executor()
            ex.op_open_document(str(document), readonly=True, resolve_lightweight=True)
            if document == path and fmt == "pdf":
                drawing = ex
            return ex.native_references(active_only=True)

        try:
            if not self.sw.SetCurrentWorkingDirectory(str(path.parent)):
                raise CadError(NATIVE_ERROR, f"could not set the SolidWorks reference search directory to {path.parent}")
            if fmt == "pdf" and path in references:
                output, _ = export_verified_pdf(path, references, load, lambda: self.export(path, fmt, out), label="published")
                try:
                    verify_technical_note_print(output, drawing.drawing_technical_notes())
                except TechnicalNotePrintError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"released PDF for {path.name} has {exc}",
                                   details={"technical_note_print_checks": exc.checks}) from exc
                try:
                    verify_hole_note_print(output, drawing.drawing_hole_notes())
                except HoleNotePrintError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"released PDF for {path.name} has {exc}",
                                   details={"hole_note_print_checks": exc.checks}) from exc
                try:
                    verify_pocket_floor_finish_print(output, drawing.drawing_pocket_floor_finishes())
                except PocketFloorPrintError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"released PDF for {path.name} has {exc}",
                                   details={"pocket_floor_finish_print_checks": exc.checks}) from exc
                try:
                    verify_title_treatment_print(output, drawing.drawing_title_treatment_cells())
                except TitleTreatmentPrintError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"released PDF for {path.name} has {exc}",
                                   details={"title_treatment_print_checks": exc.checks}) from exc
                return output
            verify_published_references(path, references, load)
            return self.export(path, fmt, out)
        except CadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CadError(NATIVE_ERROR, f"SolidWorks could not export the published document {path}: {exc}") from exc
        finally:
            try:
                opened = {item for item in self._open_documents().keys() - before if item in files or item.is_relative_to(release)}
                dependencies = {item: references.get(item, set()) & opened for item in sorted(opened)}
                self.unload_generated(list(reversed(tuple(TopologicalSorter(dependencies).static_order()))))
            finally:
                self.sw.SetCurrentWorkingDirectory(previous_dir)

    def _open_documents(self, resolved_paths: dict[str, Path] | None = None) -> dict[Path, Any]:
        if resolved_paths is None:
            resolved_paths = {}
        documents = {}
        for doc in self.sw.GetDocuments() or ():
            filename = doc.GetPathName()
            if filename:
                if filename not in resolved_paths:
                    resolved_paths[filename] = Path(filename).resolve()
                documents[resolved_paths[filename]] = doc
        return documents

    def _opened_since(self, before) -> set[Path]:
        """这一步新出现、可以关掉的文件。用户同时在这个 SolidWorks 里打开的留着：关掉会丢没保存的修改。

        随装配或图纸载入的零件没有自己的窗口（Visible 为 False），照常关闭。"""
        own = getattr(getattr(self, "sw", None), "own_files", None)
        opened = {path: doc for path, doc in self._open_documents().items() if path not in before}
        if not isinstance(own, set):
            return set(opened)

        def users(path, doc):
            if str(path).casefold() in own:
                return False
            try:
                return doc.Visible is True
            except Exception:  # noqa: BLE001  读不到就按原来的规则关闭
                return False

        return {path for path, doc in opened.items() if not users(path, doc)}

    def unload_generated(self, paths: list[Path]) -> None:
        # The session can close referenced files along with their owner. Refresh
        # the live list after each close, reusing canonical paths during this pass.
        resolved_paths = {}
        resident = self._open_documents(resolved_paths)
        for path in paths:
            filename = str(path)
            path = resolved_paths[filename] if filename in resolved_paths else path.resolve()
            doc = resident.get(path)
            if doc is None:
                continue
            title = doc.GetTitle()
            if not title or any(other != path and candidate.GetTitle().casefold() == title.casefold()
                                for other, candidate in resident.items()):
                raise CadError(NATIVE_ERROR, f"SolidWorks cannot identify a unique document title for {path}")
            # No document wrapper from the previous enumeration should survive
            # the close, including referenced parts SW may unload with their owner.
            del doc, resident
            self._observe_project_memory()
            self.sw.CloseDoc(title)
            resident = self._open_documents(resolved_paths)
            if path in resident:
                raise CadError(NATIVE_ERROR, f"SolidWorks kept {path.name} in session",
                               hint="关闭引用该模型的文档后重试")

    def close_all(self) -> None:
        """撤销修改前放开本程序打开的文件。用户自己打开的窗口和没存过的新文件一律不关：关掉就丢了。"""
        order = {".slddrw": 0, ".sldasm": 1}  # 先关引用别人的，再关被引用的
        own = getattr(self.sw, "own_files", None) or set()
        ours = [path for path in self._open_documents() if str(path).casefold() in own]
        self.unload_generated(sorted(ours, key=lambda p: (order.get(p.suffix.casefold(), 2), str(p))))
