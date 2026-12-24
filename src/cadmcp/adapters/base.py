"""适配器接口。Gateway 负责 IR 解析/规则/出图规划；适配器只负责"编译成原生模型并测量"。"""
from __future__ import annotations

from ..errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..annotation_refs import annotation_reference_report, precision_annotations
from ..assembly_quality import AssemblyPlacementControls, PlacementDatumUpdate
from ..detailing import DrawingPlan, DrawingRevisionPlan
from ..ir.assembly import AssemblySpec
from ..ir.assembly_resolve import Mat, ResolvedAssembly, SourceInfo
from ..ir.part import PartSpec
from ..ir.resolve import ResolvedPart
from ..native_bom import DrawingBomRow, NativeBomOccurrence

# 能力级别：full / partial / none
CAPABILITIES = [
    "build_part.extrude", "build_part.shaft", "build_part.sheet_metal", "build_part.material_density",
    "build_assembly", "build_assembly.offset_csys", "build_drawing",
    "open_existing", "set_parameters_existing", "revise_plate_holes", "replace_component", "interference.exact", "mass_properties",
    "native_readback", "drawing.native_tolerances", "drawing.native_layout", "export.step", "export.pdf", "export.dxf", "screenshot",
    "export.svg",
]


@dataclass
class BuildResult:
    path: Path
    regen: dict[str, Any]  # {"status": ok|warnings|errors, "errors": [...], "warnings": [...]}
    measured: dict[str, Any] = field(default_factory=dict)  # CAD 实测：mass_kg, bbox_mm
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlateDrawingBaseline:
    views: tuple[str, ...]
    hole_tags: dict[tuple[str, int], str] = field(default_factory=dict, kw_only=True)
    tolerance_frames: list[dict] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class PlateDependentSnapshot:
    report: dict[str, Any]
    content: Any


@dataclass(frozen=True)
class ReboundFile:
    references: int
    before_sha256: str
    after_sha256: str


class DrawingReferenceReadback(dict[Path, set[Path]]):
    """The loaded reference map with optional configuration and print evidence."""

    def __init__(self, loaded: dict[Path, set[Path]], suppressed: dict[Path, set[Path]]):
        super().__init__(loaded)
        self.suppressed = suppressed
        self.bom_table_layouts: tuple[dict, ...] = ()
        self.isometric_views: tuple[dict, ...] = ()
        self.circular_bom_balloons: tuple[dict, ...] = ()
        self.technical_notes: tuple[dict, ...] = ()
        self.hole_notes: tuple[dict, ...] = ()
        self.pocket_floor_finishes: tuple[dict, ...] = ()
        self.shaft_bore_depths: tuple[dict, ...] = ()
        self.formed_pitches: tuple[dict, ...] = ()
        self.corner_notes: tuple[dict, ...] = ()
        self.title_treatment_cells: tuple[dict, ...] = ()
        self.title_metadata_cells: tuple[dict, ...] = ()

    @property
    def loaded(self) -> dict[Path, set[Path]]:
        return self


class CadAdapter(ABC):
    cad: str
    version: str
    ext: dict[str, str]  # kind → 文件扩展名
    supports_broken_view: bool = True  # 能生成原生断开视图（细长轴缩短绘制）；否则平台按全长规划
    supports_release_revision: bool = False
    delivers_drawing_pdf: bool = False  # 改版和修订发布同时交付原生图纸和 PDF
    tracks_external_references: bool = False
    verifies_native_edit_interference: bool = False
    supports_general_surface_finish: bool = False
    tracks_native_specs: bool = False
    supports_source_reference_map: bool = False
    supports_balloon_view: bool = False  # 序号可标在主视图以外的视图（plan.balloon_view）
    supports_bom_continuation: bool = False  # 明细表标题栏左边续排 / A4 续页（plan.bom_layout != "above"）

    @abstractmethod
    def info(self) -> dict[str, Any]: ...

    def has_library_item(self, code: str) -> bool:
        """本 CAD 是否有该标准件/外购件的原生模型；没有时平台会生成包络块占位零件。"""
        return True

    @abstractmethod
    def capabilities(self) -> dict[str, str]: ...

    @abstractmethod
    def file_version(self, path: Path) -> tuple[str, str | None] | None:
        """返回 (cad, version)，格式未记录应用版本时 version 为 None，无法识别文件时返回 None。"""

    @abstractmethod
    def build_part(self, spec: PartSpec, resolved: ResolvedPart, out_dir: Path) -> BuildResult: ...

    @abstractmethod
    def build_assembly(self, spec: AssemblySpec, resolved: ResolvedAssembly, out_dir: Path,
                       component_files: dict[str, Path]) -> BuildResult: ...

    @abstractmethod
    def build_drawing(self, plan: DrawingPlan, model_file: Path, out_dir: Path,
                      model: ResolvedPart | ResolvedAssembly) -> BuildResult: ...

    def revise_plate_drawing(self, drawing: Path, plan: DrawingPlan, model_file: Path, out_dir: Path,
                             model: ResolvedPart, *, baseline: PlateDrawingBaseline | None = None) -> BuildResult:
        """Update an existing plate drawing during a registered hole-position revision."""
        return self.build_drawing(plan, model_file, out_dir, model)

    def capture_plate_drawing(self, drawing: Path, model_file: Path, model: ResolvedPart,
                              plan: DrawingPlan) -> PlateDrawingBaseline | None:
        """Capture native evidence that is only available before the master changes."""
        return None

    def plate_drawing_views(self, drawing: Path) -> list[str] | None:
        """Return the existing native view layout when hole revision updates the drawing in place."""
        return None

    def capture_plate_dependent(self, path: Path, *, resizing: bool = False) -> PlateDependentSnapshot | None:
        """Read the assembly or assembly drawing content to preserve during native regeneration."""
        return None

    def read_mounting_bores(self, path: Path, expected: dict[str, tuple[Path, Mat, str | None]]) -> dict:
        """Read bore walls of saved top-level occurrences, keyed by resolved instance ID."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot read mounting bores")

    def read_insert_faces(self, path: Path, expected: dict[str, tuple[Path, Mat, str | None]]) -> dict:
        """Read bore walls, external cylinders and planar disks of saved occurrences."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot read insert faces")

    def measure_interference(self, path: Path) -> dict[str, Any] | None:
        """Measure solid intersections in the native assembly when supported."""
        return None

    def read_assembly_bom(self, path: Path, references: dict[Path, set[Path]]) -> NativeBomOccurrence:
        """Read the native assembly's included occurrence hierarchy and model metadata."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot read a native assembly BOM")

    def read_component_source(self, path: Path, source: str, *, references: dict[Path, set[Path]] | None = None) -> SourceInfo:
        """Measure a saved native file for reuse in a specification-driven assembly."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot build with a native workspace component")

    def read_drawing_bom(self, drawing: Path, assembly: Path, configuration: str | None) -> list[DrawingBomRow]:
        """Read displayed top-level BOM rows and the native models they represent."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot read a native drawing BOM for comparison")

    def prepare_edit_measurement(self, paths: list[Path]) -> None:
        """Release saved work documents before taking a native measurement."""
        self.unload_generated(paths)

    def measure_edit_interference(self, path: Path, preload: tuple[Path, ...]) -> dict[str, Any] | None:
        return self.measure_interference(path)

    # ---- 修改现有模型（可选能力）----
    def inspect(self, path: Path) -> dict[str, Any]:
        """特征树、尺寸、方程式/全局变量、属性、材料、质量。"""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: inspect existing models not supported")

    def apply_edits(self, path: Path, edits: list[Any]) -> dict[str, Any]:
        """执行修改并重建；返回 {regen, after}，支持原生迭代的目标可附带实际保存路径 native_file。"""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: editing existing models not supported")

    def prepare_edit_save(self, path: Path, dependents: list[Path]) -> None:
        """Release saved native documents that could keep the edited model resident."""

    def inspect_saved_controls(self, path: Path, configuration: str | None) -> dict[str, Any]:
        """Read controls from an exact saved native model."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: saved control inspection is unsupported")

    def library_path(self, code: str) -> Path | None:
        """标准件/外购件原生模型文件；None 时平台生成包络占位件。"""
        return None

    def references(self, path: Path) -> list[str] | None:
        """装配/工程图直接引用的文件（文件中保存的路径，可能是绝对路径或仅文件名）；不是装配/工程图时返回 None。"""
        return None

    def saved_reference_paths(self, path: Path, directory: Path) -> set[Path] | None:
        """Read exact saved references without searching for same-name files."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad} cannot import saved references")

    def reference_paths(self, path: Path, preload: tuple[Path, ...] = ()) -> set[Path] | None:
        """Read canonical paths to direct references in an assembly or drawing."""
        return None

    def require_cold_external_references(self, paths: set[Path]) -> None:
        """Ensure checked external files will be read from disk instead of a resident document."""

    def document_version(self, filename: str) -> tuple[str, int]:
        """Return the logical CAD filename and the on-disk iteration."""
        return filename, 0

    def document_key(self, path: Path) -> tuple[Path, str]:
        return path.parent.resolve(), self.document_version(path.name)[0].casefold()

    def current_document(self, path: Path) -> Path | None:
        if not path.parent.is_dir():
            return None
        name = self.document_version(path.name)[0].casefold()
        matches = []
        for item in path.parent.iterdir():
            logical, iteration = self.document_version(item.name)
            if logical.casefold() == name and item.is_file():
                matches.append((iteration, item))
        return max(matches)[1] if matches else None

    def native_documents(self, root: Path, kinds: tuple[str, ...]) -> list[Path]:
        """Find the current native file of each document in a directory tree."""
        allowed = {self.ext[kind].casefold() for kind in kinds}
        current: dict[tuple[Path, str], tuple[int, Path]] = {}
        for path in sorted(root.rglob("*"), key=lambda p: p.as_posix()):
            logical, revision = self.document_version(path.name)
            if Path(logical).suffix.casefold() not in allowed or not path.is_file():
                continue
            key = path.parent.resolve(), logical.casefold()
            if key not in current or revision > current[key][0]:
                current[key] = revision, path
        return sorted((path for _, path in current.values()), key=lambda p: p.as_posix())

    def where_used(self, path: Path, search_dir: Path) -> list[Path]:
        """search_dir 中直接引用 path 的装配/工程图。"""
        out = []
        name = self.document_version(path.name)[0].casefold()
        for q in self.native_documents(search_dir, ("assembly", "drawing")):
            if self.document_key(q) != self.document_key(path):
                refs = self.references(q) or []
                if any(self.document_version(Path(r.replace("\\", "/")).name)[0].casefold() == name for r in refs):
                    out.append(q)
        return out

    def refresh(self, path: Path, preload: list[Path] | None = None, *, defer_pdf: bool = False,
                drawing_weight: str | None = None, expected_annotations: list[dict] | None = None) -> dict[str, Any]:
        """重建引用文档（装配/工程图）并保存；preload = 先在内存中打开的已修改文件（保证引用到新版本）。
        工程图返回悬空标注数，适配器可附带实际保存路径 native_file。支持 PDF 交付的适配器在 defer_pdf 时把导出留给调用方。"""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: refresh not supported")

    def check_assembly_moves(self, path: Path, native: dict, moves: dict[int, Mat], possible_followers: dict[int, int],
                             datums: dict[int, tuple[str, Mat]], parameters: dict[str, float]) -> AssemblyPlacementControls:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native assembly placement edits are unsupported")

    def read_assembly_revision(self, path: Path, references: set[Path]) -> dict:
        return self.read_cold_native(path, references)

    def check_part_datums(self, path: Path, changes: dict[str, tuple[Mat, Mat]]) -> tuple[PlacementDatumUpdate, ...]:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native part coordinate system edits are unsupported")

    def verify_saved_datums(self, path: Path, datums: tuple[PlacementDatumUpdate, ...]) -> None:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: saved coordinate system verification is unsupported")

    def move_assembly(self, path: Path, moves: dict[int, Mat], controls: AssemblyPlacementControls,
                      parameters: dict[str, float], preload: list[Path]) -> dict:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native assembly placement edits are unsupported")

    def retarget(self, path: Path, by_name: dict[str, Path], *, by_path: dict[Path, Path] | None = None) -> int:
        """Retarget native references using exact file paths when supplied, or names for known copies."""
        return 0

    def bind_source_copies(self, copies: dict[Path, Path]) -> dict[Path, ReboundFile]:
        """Rebind references between imported files. Maps each copy path to its original path."""
        return {}

    def bind_mapped_source_copies(self, copies: dict[Path, Path], reference_map: dict[Path, Path], *,
                                  require_mapped: bool) -> dict[Path, ReboundFile]:
        """Rebind copied documents with an explicit mapping from saved paths to imported source paths."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: mapping historical source paths is unsupported")

    def prepare_release(self, staged: Path, work: Path, destination: Path,
                        source_paths: dict[str, str]) -> dict[str, dict[str, Any]]:
        """Prepare native references in a staged release and report the saved paths by relative filename."""
        return {}

    def stamp_release_drawing(self, path: Path, plan: DrawingPlan | DrawingRevisionPlan,
                              references: set[Path]) -> Path | None:
        """Write and validate release metadata, optionally returning the newly saved iteration."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: stamping an existing drawing is unsupported")

    def prepare_release_with_stamps(self, staged, work, destination, source_paths, stamp):
        records = self.prepare_release(staged, work, destination, source_paths)
        stamp(records)
        return records

    @abstractmethod
    def open(self, path: Path, readonly: bool) -> dict[str, Any]: ...

    def read_native(self, path: Path) -> dict[str, Any]:
        """Open the exact file and read CAD geometry or resolved document references."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native readback is unsupported")

    def learn_survey(self, path: Path) -> tuple[dict | None, dict | None, dict | None, list[str]]:
        """学习现有项目：只读回读一个原生文件，返回 (inspect, read_native, 学习专用补充, 错误)。
        默认组合 inspect 与 read_native；适配器可覆盖成只打开一次并补充图纸页、视图、公差等。"""
        results: list[dict | None] = [None, None]
        errors = []
        for i, reader in enumerate((self.inspect, self.read_native)):
            try:
                results[i] = reader(path)
            except CadError as exc:
                if exc.code != CAPABILITY_UNSUPPORTED:
                    errors.append(f"{reader.__name__}: {exc.message}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{reader.__name__}: {type(exc).__name__}: {exc}")
        return results[0], results[1], None, errors

    def shaft_revision_edits(self, part, native: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Translate a resolved shaft profile to edits of the existing native driving controls."""
        return None

    def read_recovery_part(self, path: Path, spec, resolved) -> dict[str, Any]:
        return self.read_cold_native(path, set())

    def same_assembly_constraints(self, before, after, *, moved: bool) -> bool:
        """原位修改装配后约束是否没有意外变化；moved = 本次修改挪动过组件。"""
        return before == after

    def assembly_occurrences(self, native: dict[str, Any]):
        """Translate cold native assembly placements to IR axes and millimeters."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native assembly placement readback is unsupported")

    def read_cold_native(self, path: Path, expected_references: set[Path]) -> dict[str, Any]:
        """Read a native file from disk and close every document loaded during the read."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: cold native readback is unsupported")

    def read_drawing_bom_table_layouts(self, drawing: Path, references: set[Path]) -> tuple[dict, ...]:
        """Return the saved, visible BOM table bounds in sheet millimetres when available."""
        return ()

    def read_drawing_bom_print_geometry(self, drawing: Path, references: set[Path]) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
        """Return saved BOM table bounds and circular balloon locations by sheet."""
        return self.read_drawing_bom_table_layouts(drawing, references), ()

    def match_drawing_length_targets(self, path: Path, references: set[Path],
                                     changed: dict[str, tuple[list[str], list[str]]]) -> set[str]:
        """Return dimensions for which different target tokens resolve to the same CAD entities."""
        return set()

    def read_cold_tolerance_drawing(self, path: Path, expected_references: set[Path],
                                    baseline: list[dict] | None = None) -> dict[str, Any]:
        """Read tolerance frames that can be compared after moving the drawing and its model."""
        result = self.read_cold_native(path, expected_references)
        if baseline is not None and result.get("tolerance_frames") is not None:
            rows = precision_annotations(result, baseline=baseline)
            result["tolerance_reference_comparison"] = annotation_reference_report(rows, baseline)
        return result

    @abstractmethod
    def regenerate(self, path: Path) -> dict[str, Any]: ...

    @abstractmethod
    def export(self, path: Path, fmt: str, out: Path) -> Path: ...

    def export_working_pdf(self, drawing: Path, out: Path, preload: tuple[Path, ...],
                           references: dict[Path, set[Path]]) -> tuple[Path, dict[Path, set[Path]]]:
        """Export and return the reference paths observed in the native export session."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: verified working PDF export is unsupported")

    def drawing_pdf_sheets(self, drawing: Path) -> tuple[tuple[float, float] | None, ...] | None:
        """Read native sheets in order, with paper dimensions in mm where available."""
        return None

    def read_published_drawing_layout(self, drawing: Path, references: set[Path]) -> dict[str, Any]:
        """Read paper dimensions and every model-view outline of a saved single-sheet drawing in mm."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: native drawing layout readback is unsupported")

    def drawing_annotation_references(self, drawing: Path, preload: tuple[Path, ...] = ()) -> list[dict] | None:
        """Capture existing annotations before their model inputs are edited."""
        return None

    def verify_drawing_annotation_references(self, drawing: Path, preload: tuple[Path, ...], baseline: list[dict]) -> dict:
        from ..annotation_refs import annotation_reference_report

        return annotation_reference_report(self.drawing_annotation_references(drawing, preload), baseline)

    def export_published(self, path: Path, fmt: str, out: Path, release: Path,
                         references: dict[Path, set[Path]]) -> Path:
        return self.export(path, fmt, out)

    def export_regenerated_drawing(self, path: Path, out: Path, references: dict[Path, set[Path]]) -> Path:
        """Regenerate a drawing in memory, verify its native content, and export a PDF for comparison."""
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: drawing regeneration verification is unsupported")

    def unload_generated(self, paths: list[Path]) -> None:
        """Release generated documents before replacement. Callers order dependents first."""

    def unload_for_rollback(self, paths: list[Path]) -> None:
        self.unload_generated(paths)

    def close_all(self) -> None:
        """回滚前关闭所有文档（释放文件锁）。"""


def published_export_files(path: Path, release: Path, references: dict[Path, set[Path]], *, include_external=False) -> set[Path]:
    return {path, *references} | {child for refs in references.values() for child in refs
                                if include_external or child.is_relative_to(release)}


def require_cold_export(open_paths: set[Path], files: set[Path]) -> None:
    if loaded := sorted(open_paths & files):
        raise CadError(NATIVE_ERROR, f"published files already loaded: {', '.join(map(str, loaded))}",
                       hint="关闭列出的发布文件后重试，以读取磁盘版本")


def verify_published_references(path: Path, references: dict[Path, set[Path]],
                                read: Callable[[Path], tuple[list[Path], list[str]]]) -> None:
    _read_reference_graph(path, references, read, label="published")


def export_verified_pdf(path: Path, references: dict[Path, set[Path]], read: Callable[[Path], tuple[list[Path], list[str]]],
                        export: Callable[[], Path], *, label: str) -> tuple[Path, dict[Path, set[Path]]]:
    before = _read_reference_graph(path, references, read, label=label)
    if references[path] and not before[path]:
        raise CadError(NATIVE_ERROR, f"{label} drawing {path} did not load any of its saved model references")
    out = export()
    if _read_reference_graph(path, references, read, label=label) != before:
        raise CadError(NATIVE_ERROR, f"{label} references changed during PDF export for {path}")
    return out, before


def _read_reference_graph(path: Path, references: dict[Path, set[Path]],
                          read: Callable[[Path], tuple[list[Path], list[str]]], *, label: str) -> dict[Path, set[Path]]:
    pending = [path]
    checked = {}
    while pending:
        owner = pending.pop()
        if owner in checked or owner not in references:
            continue
        loaded, unresolved = read(owner)
        checked[owner] = actual = set(loaded)
        unexpected = sorted(actual - references[owner])
        if unexpected or unresolved:
            raise CadError(NATIVE_ERROR, f"{label} references for {owner} could not be verified",
                           hint=f"unexpected={list(map(str, unexpected))}, unresolved={unresolved}")
        pending.extend(loaded)
    return checked
