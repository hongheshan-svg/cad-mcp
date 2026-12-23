"""Gateway 核心服务（与 MCP 传输无关，便于测试）。

工作区中的 <name>.spec.json 保留设计规格。检查点同时保存原生文件和会话模型注册表，
以便回滚时保留已经保存的原生改动和关联图纸。
"""
from __future__ import annotations

import csv
import json
import logging
import math
import ntpath
import shutil
import threading
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from .. import calc as calc_mod, general_tolerances, platform_files, rules
from ..adapters.base import BuildResult, CadAdapter, DrawingReferenceReadback, PlateDependentSnapshot, PlateDrawingBaseline
from ..adapters.dxf import inspect_flat_dxf
from ..adapters.mock import MockAdapter
from ..annotation_refs import (planned_surface_finishes, planned_tolerance_frames, precision_annotations, verify_datum_tags,
                               verify_saved_pocket_floor_finishes, verify_surface_finishes, verify_tolerance_frames)
from ..assembly_quality import (AssemblyPlacementControls, PlacementDatumUpdate, match_assembly_occurrences,
                                plan_assembly_moves, plan_part_datums, read_saved_datums, verify_assembly_placements)
from ..detailing import (DrawingRevisionPlan, bom_capacity_above, check_drawing, pilot_note_plan,
                         plan_assembly_drawing, plan_part_drawing, retain_hole_table_tags, slot_note_plan)
from ..drawing_quality import (drawing_bom_inventory, drawing_note_inventory, native_drawing_lengths, planned_drawing_lengths,
                               revised_native_print_views, verify_drawing_length_bindings, verify_drawing_length_measurements,
                               verify_drawing_notes, verify_saved_edge_distances, verify_saved_face_notes,
                               verify_saved_hole_diameters, verify_saved_section_floors,
                               verify_saved_shaft_diameters, verify_saved_sheet_metal_dimensions)
from ..errors import (POLICY_DENIED, REF_NOT_FOUND, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, DOC_NOT_FOUND, NATIVE_ERROR, NO_CHANGE_SESSION, PARAM_NOT_FOUND, SPEC_INVALID,
                      TARGET_UNAVAILABLE, CadError)
from ..hole_check import HoleCheck, check_hole_callouts
from ..textfile import read_user_text
from ..tap_layout import TapReference, compare_spec as compare_tap_spec, resolve_layout as resolve_tap_layout
from ..selection import SelectionReview, compare_selection
from ..ordinate_candidates import ordinate_review
from ..source_review import alternate_pdfs, source_status, source_summary
from ..materials import cad_mass_comparison, density_review, mass_balance
from ..native_bom import part_bom_kind, property_key
from ..view_dimensions import ViewDimensionCheck, verify_view_dimensions
from ..interference import measured_interferences, verify_interferences
from . import release_gates
from ..ir import AssemblySpec, DrawingSpec, PartSpec, ViewSpec
from ..design_workflow import advice
from ..ir.assembly_resolve import (fit_gaps, gear_pairs, part_fits, part_revolve, Mat, ResolvedAssembly, SourceInfo, aabb_interference, interface_check, revolve_interference,
                                  resolve_assembly)
from ..ir.common import temporary_name
from ..ir.drawing import SIGNATURE_KEYS, sheet_template_key
from ..ir.part import parameterized_coordinate_references
from ..ir.plate_revision import (HoleMove, move_plate_holes, native_dimension_key, plan_thickness_dimensions,
                                 plan_thickness_layout, plate_bounds, plate_holes, plate_thickness_parameter, retain_plate_datum_views,
                                 verify_native_plate,
                                 verify_resized_dimensions, verify_thickness_layout)
from ..ir.resolve import Box, ResolvedPart, ResolvedRef, resolve_part
from ..library import Library
from ..pdf_delivery import (BalloonFramePrintError, BomPrintError, HoleNotePrintError, PocketFloorPrintError,
                            ShaftBoreDepthPrintError, TechnicalNotePrintError,
                            TitleMetadataPrintError, TitleTreatmentPrintError,
                            bind_saved_print_views, compare_drawing_pdf, drawing_print_views, has_pdf_signature,
                            inspect_balloon_frame_pages, inspect_drawing_pdf, inspect_native_drawing_pdf, inspect_ordinate_repair_print,
                            verify_balloon_frame_checks, verify_bom_print, verify_hole_note_print, verify_ordinate_print_replay, verify_pocket_floor_finish_print,
                            verify_shaft_bore_depth_print, verify_technical_note_print,
                            verify_title_metadata_print, verify_title_treatment_print)
from ..policy import Policy
from ..release import (ExternalNativeReferences, PublishedRevision, _component, _file, assembly_bom_filename, flat_dxf_filename, step_filename,
                       validate_revision_history, verify_bom_workbook, verify_companion_pdf, verify_drawing_layout_evidence,
                       verify_drawing_dimension_evidence, verify_drawing_regeneration, verify_native_drawing_layout,
                       verify_native_print_evidence, verify_working_drawing_dimension_evidence)
from .. import output_areas
from ..changeset import ChangeSession, _sha, _sha256, refuse_foreign
from ..licensing import is_packaged
from ..versioning import decide_open
from .drawing_delivery import drawing_delivery, external_drawing_checks, invalid_registered_drawings


def _drawing_with_views(spec: DrawingSpec, views) -> DrawingSpec:
    configured = {view.type: view for view in spec.views}
    return spec.model_copy(update={"views": [configured.get(view) or ViewSpec(type=view) for view in views]})


def _write_spec(path: Path, spec: PartSpec | AssemblySpec | DrawingSpec) -> None:
    # The planner simplifies the default views only if the author left views unspecified.
    exclude = spec.implicit_layout_fields() if isinstance(spec, DrawingSpec) else set()
    path.write_text(spec.model_dump_json(indent=1, exclude=exclude), encoding="utf-8")
    platform_files.record(path)


@dataclass
class Target:
    id: str
    adapter: CadAdapter
    node: str = "local"
    lock: threading.RLock = field(default_factory=threading.RLock)
    generated_session: str | None = None
    part_drawing_frame_left_mm: float = 5.0
    drawing_frame_left_mm: float = 5.0

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "node": self.node, **self.adapter.info()}


@dataclass
class Model:
    name: str
    kind: str  # part | assembly | drawing
    spec: Any
    resolved: Any
    file: Path
    deps: set[str]
    regen: dict[str, Any]
    findings: list[dict[str, Any]]
    measured: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    needs_rebuild: bool = False
    spec_basis_sha256: str | None = None  # Last native document saved through the registered spec.
    edited_outside_spec: bool = False

    def brief(self) -> dict[str, Any]:
        s = rules.summarize(self.findings)
        return {"name": self.name, "kind": self.kind, "file": str(self.file), "regen": self.regen["status"],
                "errors": s["errors"], "warnings": s["warnings"], "deps": sorted(self.deps),
                **({"edited_outside_spec": True} if self.edited_outside_spec else {}),
                **({"needs_rebuild": True} if self.needs_rebuild else {})}

    def require_current(self) -> None:
        if self.needs_rebuild:
            raise CadError(CHECKS_NOT_PASSED, f"{self.name} needs rebuild after an unfinished replacement",
                           hint="重试原变更，或按零件、装配、工程图的顺序重新生成")


@dataclass(frozen=True)
class WorkingNativeInputs:
    references: dict[Path, set[Path]]
    native_sha256: dict[str, str]
    external: ExternalNativeReferences

    def workspace_digests(self, work: Path) -> dict[Path, str]:
        return {work / name: digest for name, digest in self.native_sha256.items()}


@dataclass(frozen=True)
class PlateResizeDrawingBaseline:
    snapshot: PlateDependentSnapshot
    targets: dict[tuple, float]
    inputs: WorkingNativeInputs
    layout: dict


@dataclass(frozen=True)
class WorkingExternalInputs:
    direct: dict[Path, set[Path]]
    snapshot: ExternalNativeReferences


def make_adapter(cfg: dict[str, Any], *, recovery_host=None) -> CadAdapter:
    kind = cfg.get("adapter", "mock")
    if kind == "mock":
        return MockAdapter(cfg["cad"], str(cfg["version"]))
    if kind == "solidworks":
        from ..adapters.solidworks.adapter import SolidWorksAdapter
        keys = ("visible", "templates", "material_map", "library_root", "holes_via", "view_map",
                "recycle_memory_mb", "recycle_every", "memory_hard_limit_mb", "memory_reserve_mb")
        kwargs = {k: cfg[k] for k in keys if k in cfg}
        if recovery_host is not None:
            kwargs["recovery_host"] = recovery_host
        return SolidWorksAdapter(str(cfg["version"]), **kwargs)
    if kind == "creo":
        from ..adapters.creo.adapter import CreoAdapter
        keys = ("start_part", "udf_dir", "library_root", "templates", "sheet_unit_scale", "view_map", "toolkit")
        return CreoAdapter(str(cfg["version"]), **cfg.get("creoson", {}), **{k: cfg[k] for k in keys if k in cfg})
    if kind == "inventor":
        from ..adapters.inventor.adapter import InventorAdapter
        return InventorAdapter(str(cfg["version"]), **{k: cfg[k] for k in ("visible", "templates") if k in cfg})
    if kind == "nx":
        from ..adapters.nx.adapter import NXAdapter
        return NXAdapter(str(cfg["version"]), **{k: cfg[k] for k in ("run_journal", "timeout", "step_settings") if k in cfg})
    if kind == "solidedge":
        from ..adapters.solidedge.adapter import SolidEdgeAdapter
        keys = ("visible", "part_template", "draft_template", "assembly_template")
        return SolidEdgeAdapter(str(cfg["version"]), **{k: cfg[k] for k in keys if k in cfg})
    if kind == "catia":
        from ..adapters.catia.adapter import CatiaAdapter
        return CatiaAdapter(str(cfg["version"]), visible=cfg.get("visible", True))
    if kind == "freecad":
        from ..adapters.freecad.adapter import FreeCADAdapter
        keys = ("python", "module_path", "timeout", "gui")
        return FreeCADAdapter(str(cfg["version"]), **{k: cfg[k] for k in keys if k in cfg})
    if kind == "solvespace":
        from ..adapters.solvespace.adapter import SolveSpaceAdapter
        keys = ("cli", "timeout")
        return SolveSpaceAdapter(str(cfg["version"]), **{k: cfg[k] for k in keys if k in cfg})
    from ..sdk.plugins import load_adapter  # 第三方适配器：入口点 cadmcp.adapters 或 包.模块:类名（见 docs/ADAPTER_SDK.md）
    return load_adapter(cfg)


LARGE_ASSEMBLY = 200  # 零件实例数超过它：工具返回精简结果（明细表实例名截断、发现截断），全量写入工作区文件
FINDINGS_CAP = 50


def _part_mass_kg(part: ResolvedPart, measured: dict) -> float:
    """Share the native mass between part drawings, assembly totals and BOM rows."""
    mass = measured.get("mass_kg")
    if (measured.get("source") in ("cad", "freecad") and type(mass) in (int, float)
            and math.isfinite(mass) and mass > 0):
        return mass
    return part.mass_kg


def _assembly_with_measured_bounds(assembly: ResolvedAssembly, measured: dict) -> ResolvedAssembly:
    """Use the same native extents for reported size and drawing dimensions.

    Keep the resolved instance boxes intact for conservative interference screening.
    """
    if bounds := measured.get("bbox_bounds_mm"):
        return replace(assembly, bbox=Box(*bounds))
    return assembly


@contextmanager
def _staged_json(path: Path):
    # Readers must see either the last complete export or its replacement.
    with TemporaryDirectory(prefix=".json-", dir=path.parent) as folder:
        staged = Path(folder) / path.name
        with staged.open("w", encoding="utf-8") as stream:
            yield stream
        staged.replace(path)


def _write_review_json(path: Path, report: dict) -> None:
    # prepare_review already stages the entire directory before publication.
    with path.open("w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)


def _compact(result: dict[str, Any], full_path: Path, n_instances: int) -> dict[str, Any]:
    """大装配的工具返回：避免撑爆模型上下文（DESIGN §2 #6）。全量结果写 full_path，返回里标出文件与截断前的总数。"""
    if n_instances <= LARGE_ASSEMBLY:
        return result
    with _staged_json(full_path) as stream:
        json.dump(result, stream, ensure_ascii=False, indent=1, default=str)
    platform_files.record(full_path)
    out = dict(result)
    if isinstance(out.get("bom"), list):
        out["bom"] = [{**r, "instances": r["instances"][:5], "instances_total": len(r["instances"])}
                      if len(r.get("instances", [])) > 5 else r for r in out["bom"]]
    order = {"error": 0, "warning": 1}

    def cap(fs):
        return sorted(fs, key=lambda f: order.get(f.get("severity"), 2))[:FINDINGS_CAP]
    if isinstance(out.get("rules"), dict) and len(out["rules"].get("findings", [])) > FINDINGS_CAP:
        out["rules"] = {**out["rules"], "findings": cap(out["rules"]["findings"]),
                        "findings_total": len(out["rules"]["findings"])}
    if isinstance(out.get("findings"), list) and len(out["findings"]) > FINDINGS_CAP:
        out["findings_total"], out["findings"] = len(out["findings"]), cap(out["findings"])
    out["compacted"] = {"instances": n_instances, "full_result_file": str(full_path),
                        "hint": "大装配：返回已精简；结构用 cad_get_structure 分页读取，全量见 full_result_file"}
    return out


def _check_retained_notes(spec, original, planned):
    if any("[[=" in line for line in spec.notes) and original.notes != planned.notes:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{spec.model} parameter notes changed",
                       hint="重新生成工程图以更新技术要求，不能沿用原生图纸的旧文字。")


class CadService:
    _on_demand: dict[str, tuple[dict[str, Any], Callable[[], Target]]] = {}  # 首次使用时才连接的真实 CAD；实例在 __init__ 里各建一份
    workers: dict[str, dict[str, Any]] = {}  # 节点配置里的各目标（含没连上的），界面显示连接情况用
    drawing_info_file: Path | None = None  # 桌面程序“图纸信息”页保存的设置；None = 不套用

    def __init__(self, policy: Policy, targets: list[Target] | None = None, library: Library | None = None):
        from .drawing_pool import ProjectDrawings
        self.drawing_pool = ProjectDrawings()
        self.policy = policy
        self.targets: dict[str, Target] = {t.id: t for t in (targets or [])}
        self.target_errors: dict[str, str] = {}
        self._pending_sw = {}
        self._pending_connect = {}  # 等待接回的目标原来的连接方法
        self._on_demand = {}
        self._sw_retry_lock = threading.Lock()
        self.active_target: str | None = next(iter(self.targets), None)
        self.library = library or Library.default()
        self.sessions: dict[str, ChangeSession] = {}
        self.current: str | None = None
        self.models: dict[str, dict[str, Model]] = {}  # change_id → name → Model
        self.model_checkpoints: dict[str, list[dict[str, Model]]] = {}
        self.learned = None  # 学习现有项目的结果（cadmcp.learn.store.Learned），from_config 设置
        self.design_root = None  # 设计项目目录，from_config 设置；None 时用工作区旁的 design/
        # 安装版要求 cad_change_begin 传 output_dir，图纸不落在本程序的工作区里
        self.require_output_dir = is_packaged()

    @classmethod
    def from_config(cls, node_config: str | None, policy_file: str | None = None,
                    workspace_root: str | None = None, owner: tuple[str, str] = ("stdio", ""),
                    on_demand: bool = False) -> "CadService":
        """on_demand=True：真实 CAD 只登记，首次使用该目标时才连接（桌面程序开机自启时不打开 SolidWorks）。"""
        cfg = yaml.safe_load(read_user_text(node_config)) if node_config else {}
        policy = Policy.load(policy_file or cfg.get("policy"), workspace_root or cfg.get("workspace_root"))
        workers = cfg.get("workers") or [
            {"id": "mock-sw2024", "adapter": "mock", "cad": "solidworks", "version": "2024"},
            {"id": "mock-creo10", "adapter": "mock", "cad": "creo", "version": "10.0"},
        ]
        recovery = cfg.get("project_recovery")
        if recovery is not None:
            from .project_recovery import read_header, restore_project

            header = read_header(policy, recovery)
            workers = [w for w in workers if w["id"] == header["identity"]["target"]["id"]]
            if len(workers) != 1 or workers[0].get("adapter") != "solidworks":
                raise CadError(SPEC_INVALID, "project recovery requires the original SolidWorks worker")
        svc = cls(policy)
        svc._on_demand_node = cfg.get("node_id", "local")
        svc.workers = {w["id"]: w for w in workers}
        from .drawing_pool import ProjectDrawings
        svc.drawing_pool = ProjectDrawings(cfg.get("project_drawing"))
        from ..learn.store import Learned
        svc.learned = Learned(Path(cfg.get("learn_dir") or policy.workspace_root.parent / "learned"))
        from ..learn.production_titles import configure_title_blocks
        configure_title_blocks(svc.learned.root / "title_blocks.yaml")
        from ..design.store import design_root
        svc.design_root = design_root(cfg, policy.workspace_root)
        real = [w for w in workers if w.get("adapter", "mock") != "mock"]
        if real:  # 同一台电脑只允许一个进程驱动真实 CAD（见 cad_owner）：拿不到所有权的只保留模拟目标
            from . import cad_owner
            if not cad_owner.acquire(*owner):
                msg = cad_owner.busy_message()
                for w in real:
                    svc.target_errors[w["id"]] = msg
                workers = [w for w in workers if w not in real]
        for w in workers:
            try:
                frame_left = w.get("drawing_frame_left_mm", 5.0)
                part_frame_left = w.get("part_drawing_frame_left_mm", frame_left)
                for key, value in (("drawing_frame_left_mm", frame_left), ("part_drawing_frame_left_mm", part_frame_left)):
                    if type(value) not in (float, int) or not math.isfinite(value) or not 5 <= value <= 25:
                        raise CadError(SPEC_INVALID, f"{key} must be between 5 and 25 mm for the supported title block")


                def connect(w=w, part_left=float(part_frame_left), left=float(frame_left)):
                    adapter = (make_adapter(w, recovery_host=header["identity"]["host"])
                               if recovery is not None else make_adapter(w))
                    return Target(w["id"], adapter, cfg.get("node_id", "local"),
                                  part_drawing_frame_left_mm=part_left, drawing_frame_left_mm=left)

                if on_demand and recovery is None and w in real:
                    svc._on_demand[w["id"]] = (w, connect)
                else:
                    svc.targets[w["id"]] = connect()
            except CadError as e:
                diagnostic = (e.details or {}).get("stage") in {"desktop_locked", "rot_lookup"}
                svc.target_errors[w["id"]] = f"{e.message} {e.hint}" if diagnostic and e.hint else e.message
                if recovery is None and w.get("adapter") == "solidworks":
                    from .sw_reconnect import remember_failure

                    remember_failure(svc, w, e, cfg.get("node_id", "local"), part_frame_left, frame_left)
        svc.active_target = next((w["id"] for w in workers if w["id"] in svc.targets or w["id"] in svc._on_demand), None)
        if recovery is not None:
            restore_project(svc, recovery, header)
        return svc

    # ---------------- targets ----------------
    def list_targets(self) -> dict[str, Any]:
        result = {"ok": True, "active": self.active_target, "targets": [t.describe() for t in self.targets.values()],
                  "unavailable": self.target_errors.copy()}
        if self._on_demand:
            result["on_demand"] = [
                {"id": tid, "cad": w.get("cad") or w["adapter"], "version": str(w.get("version", "")),
                 "status": "not_connected", "note": "首次使用该目标时才启动并连接 CAD，第一次调用会慢一些"}
                for tid, (w, _) in self._on_demand.items()]
        if self._pending_sw:
            result["sw_reconnect"] = {k: v.describe() for k, v in self._pending_sw.items() if k not in self.targets}
        return result

    def reconnect_sw(self, target: str) -> dict[str, Any]:
        from .sw_reconnect import reconnect

        with self._sw_retry_lock:
            return reconnect(self, target)

    def _target(self, tid: str | None = None) -> Target:
        tid = tid or (self.sessions[self.current].target_id if self.current else self.active_target)
        if tid in self._on_demand:
            self._connect_on_demand(tid)
        elif tid not in self.targets and tid in self._pending_sw:
            self._retry_pending_sw(tid)
        if tid not in self.targets:
            raise CadError(TARGET_UNAVAILABLE, f"target {tid!r} not available",
                           hint=f"available: {[*self.targets, *self._on_demand]}")
        return self.targets[tid]

    def _retry_pending_sw(self, tid: str) -> None:
        """上次等 SolidWorks 就绪失败：照首次使用的办法再连。窗口还在就接上它（开着图纸也行），已经关掉才重新启动。"""
        if tid in self._pending_connect:
            del self._pending_sw[tid]
            self._on_demand[tid] = self._pending_connect.pop(tid)
            self._connect_on_demand(tid)
        else:
            self.reconnect_sw(tid)

    def _connect_on_demand(self, tid: str) -> None:
        """连接登记过的真实 CAD。在调用工具的线程上执行（serve_on_worker 保证与之后的 COM 调用同一线程）。
        失败时保留登记，下次使用再试；可复查的 SolidWorks 握手失败转给 cad_reconnect_sw，不再另启进程。"""
        worker, connect = self._on_demand[tid]
        try:
            target = connect()
        except CadError as e:
            if worker.get("adapter") == "solidworks":
                from .sw_reconnect import remember_failure

                remember_failure(self, worker, e, self._on_demand_node, worker.get(
                    "part_drawing_frame_left_mm", worker.get("drawing_frame_left_mm", 5.0)),
                    worker.get("drawing_frame_left_mm", 5.0))
                if tid in self._pending_sw:
                    self._pending_connect[tid] = self._on_demand.pop(tid)
            self.target_errors[tid] = f"{e.message} {e.hint}" if e.hint else e.message
            logging.getLogger("cadmcp").warning("连接 %s 失败：%s %s", tid, self.target_errors[tid], e.details or "")
            raise
        del self._on_demand[tid]
        self.target_errors.pop(tid, None)
        self.targets[tid] = target
        logging.getLogger("cadmcp").info("已连接 %s", tid)

    def select_target(self, target: str) -> dict[str, Any]:
        if target not in self._on_demand:  # 只是选目标，不为此启动 CAD
            self._target(target)
        self.active_target = target
        return {"ok": True, "active": target}

    def capabilities(self, target: str | None = None) -> dict[str, Any]:
        t = self._target(target)
        return {"ok": True, "target": t.describe(), "capabilities": t.adapter.capabilities()}

    # ---------------- sessions ----------------
    def _session(self) -> ChangeSession:
        if not self.current:
            raise CadError(NO_CHANGE_SESSION, "no active change session", hint="先调用 cad_change_begin")
        return self.sessions[self.current]

    def _models(self) -> dict[str, Model]:
        return self.models[self._session().id]

    def change_begin(self, project: str, sources: list[str] | None = None, target: str | None = None,
                     base_revision: str | None = None, *, base_delivery: str | None = None,
                     reference_map: dict[str, str] | None = None, include_references: bool = False,
                     output_dir: str | None = None) -> dict[str, Any]:
        if base_revision is not None and base_delivery is not None:
            raise CadError(SPEC_INVALID, "choose either base_revision or base_delivery")
        chosen = None
        if output_dir is not None:  # 在连接或卸载任何东西之前就把不合适的目录拒掉
            chosen = output_areas.validate(self.policy, output_dir) / output_areas.RELEASE_DIR
        revision = PublishedRevision.read(self.policy, project, base_revision, chosen) if base_revision is not None else None
        history_root = None
        if revision is not None:
            history_root = revision.path.parents[1]
            if output_dir is None and history_root != self.policy.release_root:
                output_dir = str(history_root.parent)  # 续版沿用上一版所在的输出目录
        if output_dir is None and self.require_output_dir:
            raise CadError(SPEC_INVALID, "cad_change_begin 必须传 output_dir（图纸保存到那里）",
                           hint="填 AI 软件当前项目文件夹的绝对路径；没有就问用户存哪里")
        t = self._target(target or (revision.target if revision else None))
        if include_references and (not sources or base_revision is not None or base_delivery is not None):
            raise CadError(SPEC_INVALID, "include_references requires a new session with sources")
        if include_references and not t.adapter.supports_source_reference_map:
            raise CadError(CAPABILITY_UNSUPPORTED, f"{t.id} cannot import saved references")
        mapped: dict[Path, Path] = {}
        if reference_map:
            if not sources or base_revision is not None or base_delivery is not None:
                raise CadError(SPEC_INVALID, "reference_map requires a new session with sources")
            if not t.adapter.supports_source_reference_map:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.id} cannot map historical source paths")
            for stored, imported in reference_map.items():
                old, source = Path(stored), Path(imported)
                if not old.is_absolute() or not source.is_absolute():
                    raise CadError(SPEC_INVALID, "reference_map needs absolute saved and imported paths")
                self.policy.check_read(source)
                source = source.resolve()
                refuse_foreign(source, self.policy)
                if old in mapped and mapped[old] != source:
                    raise CadError(SPEC_INVALID, f"conflicting source file for saved reference {old}")
                mapped[old] = source
        bound = {}
        imported_references: dict[str, str] = {}
        restored: dict[str, Model] = {}
        restored_prints: dict[str, dict] = {}
        restored_boms: dict[str, dict] = {}
        restored_tolerances: dict[str, dict] = {}
        restored_dimensions: dict[str, dict] = {}
        delivery = None

        def prepare(s: ChangeSession) -> None:
            if revision is None:
                if include_references:
                    from ..source_import import stage_saved_references, verify_saved_references

                    imported, graph = stage_saved_references(s, t.adapter, mapped)
                s.reference_map = {str(old): str(source) for old, source in mapped.items()}
                bound.update(self._bind_source_copies(t, s, require_mapped=bool(mapped)))
                if include_references:
                    verify_saved_references(t.adapter, graph)
                    imported_references.update(imported)
                    s.log("import_references", imported, {"verified_documents": len(graph)})
            else:
                prints, boms, tolerances, dimensions = self._restore_revision(s, t, revision, restored, bound)
                restored_prints.update(prints)
                restored_boms.update(boms)
                restored_tolerances.update(tolerances)
                restored_dimensions.update(dimensions)
                if delivery is not None:
                    s.base_delivery = delivery
                    s.received_revision_history = revision.revision_history
                    facts = {**({"drawing_print_verifications": prints} if prints else {}),
                             **({"assembly_bom_verifications": boms} if boms else {}),
                             **({"drawing_tolerance_verifications": tolerances} if tolerances else {}),
                             **({"drawing_dimension_verifications": dimensions} if dimensions else {})}
                    s.log("restore_delivery", delivery, facts or None)

        with t.lock:
            if base_delivery is not None:
                from ..delivery import read_delivery_revision

                if not t.adapter.tracks_native_specs:
                    raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot continue a delivery package")
                revision, base_revision, delivery = read_delivery_revision(
                    t.adapter, self.policy, Path(base_delivery).resolve(), project, t.id)
            if t.generated_session is not None:
                previous = self.sessions[t.generated_session]
                ordered = self._model_build_order(self.models[previous.id].copy())
                native = self._continued_native_models(previous, t.adapter)
                t.adapter.unload_generated([*(previous.work / row["file"] for kind in ("drawing", "assembly", "part")
                                              for row in native.values() if row["kind"] == kind),
                                            *(m.file for m in reversed(ordered)), *previous.placeholders.values()])
            s = ChangeSession.begin(self.policy, project, t.id, sources, prepare, base_revision=base_revision,
                                    output_dir=output_dir, history_root=history_root)
            if delivery is not None:
                s.delivered = sorted(release_gates._documents(s, t.adapter, ("part", "assembly", "drawing")))
            elif revision is not None:  # 上一版记下的外来件续版后仍是外来件
                foreign = {release_gates.logical_name(t.adapter, rel) for rel in revision.foreign_files}
                s.delivered = sorted(rel for p in s.work.rglob("*") if p.is_file()
                                     and release_gates.logical_name(t.adapter, rel := p.relative_to(s.work).as_posix()) in foreign)
            self.sessions[s.id] = s
            self.models[s.id] = restored
            self.model_checkpoints[s.id] = [deepcopy(restored)]
            self.current = t.generated_session = s.id
        return {"ok": True, "change_id": s.id, "target": t.describe(), "workspace": str(s.root),
                "model_dir": str(s.work), "export_dir": str(s.out),
                **({"output_dir": str(s.output_dir)} if s.output_dir else {}),
                "copied_sources": sorted(s.source_hashes), **({"bound_references": bound} if bound else {}),
                **({"imported_references": imported_references} if include_references else {}),
                **({"reference_map": s.reference_map} if s.reference_map else {}),
                **({"base_revision": base_revision, "restored_models": list(restored),
                    "spec_sha256_verified": bool(revision.specs) and not revision.legacy_specs,
                    "external_native_references_verified": revision.external_snapshot is not None} if revision else {}),
                **({"base_delivery": delivery} if delivery is not None else {}),
                **({"restored_drawing_print_verifications": restored_prints} if restored_prints else {}),
                **({"restored_drawing_tolerance_verifications": restored_tolerances} if restored_tolerances else {}),
                **({"restored_drawing_dimension_verifications": restored_dimensions} if restored_dimensions else {}),
                **({"restored_flat_dxfs": flats} if (flats := {name: model.extra["sheet_metal_dxf"] for name, model in restored.items()
                                                              if "sheet_metal_dxf" in model.extra}) else {}),
                **({"restored_datum_verifications": datums} if (datums := {rel: {"sha256": proof["sha256"], "datums": proof["datums"]}
                                                                         for rel, proof in s.verified_native_edits.items() if "datums" in proof}) else {}),
                **({"restored_assembly_bom_verifications": restored_boms,
                    "restored_bom_workbooks": {drawing: str(s.out / "base-delivery" / proof["workbook"]["file"])
                                               for drawing, proof in restored_boms.items()}} if restored_boms else {}),
                **({"restored_native_models": self._continued_native_models(s, t.adapter)} if s.restored_native_models else {}),
                **({"restored_pdfs": {name: str(s.work / relative) for name, (relative, _) in revision.drawing_pdfs.items()}}
                   if revision and revision.drawing_pdfs else {}),
                **({"restored_calculation_files": {name: str(s.work / name) for name in revision.calculation_files}}
                   if revision and revision.calculation_files else {})}

    def _continued_native_models(self, s: ChangeSession, adapter: CadAdapter) -> dict[str, dict[str, str]]:
        native = {}
        for name, row in s.restored_native_models.items():
            if name not in self.models[s.id]:
                original = s.work / row["file"]
                current = adapter.current_document(original) or original
                native[name] = {"kind": row["kind"], "file": current.relative_to(s.work).as_posix()}
        return native

    @staticmethod
    def _native_pdf_receipts(s: ChangeSession, adapter: CadAdapter) -> dict[str, dict]:
        latest = {adapter.document_key(s.work / rel): row for rel, row in s.restored_native_pdfs.items()}
        for edit in s.edits:
            for row in edit["refreshed"]:
                if "pdf_inspection" in row:
                    latest[adapter.document_key(s.work / row["file"])] = row
        return latest

    @staticmethod
    def _matching_ordinate_checks(receipt: dict, inputs: WorkingNativeInputs) -> list[dict]:
        external = {str(path): digest for path, digest in inputs.external.digests.items()}
        if (inputs.native_sha256 == receipt.get("pdf_native_sha256")
                and external == receipt.get("pdf_external_sha256", {})):
            return receipt.get("pdf_inspection", {}).get("ordinate_print_checks", [])
        return []

    def _restore_revision(self, s: ChangeSession, t: Target, revision: PublishedRevision,
                          models: dict[str, Model], bound: dict[str, int]) -> tuple[dict[str, dict], ...]:
        from ..delivery import (is_passive_solidworks_part, verify_delivered_boms, verify_drawing_prints, verify_relocated_drawing_dimensions,
                                verify_relocated_tolerance, verify_restored_content)

        adapter = t.adapter
        if adapter.capabilities().get("native_readback", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, "restoring a published version requires native CAD readback")
        if revision.native_only and adapter.cad not in {"solidworks", "creo"}:
            raise CadError(CHECKS_NOT_PASSED, f"native-only release continuation is unavailable on {t.id}")
        outside = revision.external_snapshot
        if outside is not None:
            adapter.require_cold_external_references(set(outside.digests))
        try:
            native_order = list(TopologicalSorter({rel: revision.references.get(rel, set())
                                                   for rel in revision.documents}).static_order())
            external_order = list(TopologicalSorter({ref: outside.references.get(ref, set()) for ref in outside.digests}).static_order()) \
                if outside is not None else []
            spec_deps = {name: self._spec_dependencies(spec) for name, spec in revision.specs.items()}
            model_order = list(TopologicalSorter(spec_deps).static_order())
        except CycleError as exc:
            raise CadError(CHECKS_NOT_PASSED, "release dependencies contain a cycle") from exc
        if set(model_order) != revision.specs.keys():
            raise CadError(CHECKS_NOT_PASSED, "released specs reference unregistered models")

        native_models = dict(revision.native_models)
        native_files = {row["file"] for row in native_models.values()}
        native_files.update(revision.published[name] for name in revision.native_only & revision.published.keys())
        dependents: dict[str, set[str]] = defaultdict(set)
        for owner, children in revision.references.items():
            for child in children:
                dependents[child].add(owner)
        for name, dependencies in spec_deps.items():
            for dep in dependencies:
                dependents[revision.published[dep]].add(revision.published[name])
        pending = deque(native_files)
        while pending:
            additional = dependents[pending.popleft()] - native_files
            native_files.update(additional)
            pending.extend(additional)
        for name, rel in revision.published.items():
            if rel in native_files:
                native_models[name] = {"file": rel, "kind": revision.specs[name].kind}
        reusable = [name for name in model_order if name not in native_models]
        specs = {f"{name}.spec.json": revision.spec_files[f"{name}.spec.json"] for name in reusable}
        received_boms = revision.assembly_bom_verifications if revision.delivery_readbacks else {}
        tolerance_baselines = revision.drawing_tolerance_verifications
        dimension_baselines = revision.drawing_dimension_verifications
        print_baselines = revision.native_print_verifications
        ordinate_baselines = {name: checks for name, row in revision.native_pdf_inspections.items()
                              if (checks := row.get("ordinate_print_checks"))}
        workbooks = {proof["workbook"]["file"]: proof["workbook"]["sha256"] for proof in received_boms.values()}
        workbook_root = s.out / "base-delivery"
        files = {**revision.documents, **specs, **dict(revision.drawing_pdfs.values()), **revision.calculation_files}
        for rel, digest in (files | workbooks).items():
            original, copy = revision.path / rel, (workbook_root if rel in workbooks else s.work) / rel
            if copy.exists():
                raise CadError(SPEC_INVALID, f"imported source collides with published file {rel}")
            copy.parent.mkdir(parents=True, exist_ok=True)
            with original.open("rb") as source, copy.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            if _sha256(copy) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"released file {rel} differs from its recorded SHA-256")
            if rel in specs and rel not in revision.foreign_files:
                platform_files.record(copy)  # 本平台写进发布版的规格

        copies = {(s.work / rel): revision.path / rel for rel in revision.documents}
        s.verified_native_edits.update({rel: {key: value for key, value in proof.items() if key in ("sha256", "configurations", "datums")}
                                        for rel, proof in revision.verified_native_edits.items()})
        s.placeholders.update({name: s.work / rel for name, rel in revision.placeholders.items()})
        docs = {name: s.work / rel for name, rel in revision.published.items()}
        native_docs = {**{name: {"file": rel, "kind": revision.specs[name].kind} for name, rel in revision.published.items()},
                       **native_models}
        names = {row["file"]: name for name, row in native_docs.items()}
        for row in native_docs.values():
            path = s.work / row["file"]
            logical = adapter.document_version(path.name)[0]
            if Path(logical).suffix.casefold() != adapter.ext[row["kind"]].casefold():
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.id} cannot continue native file {path.name}")
        pdfs = {rel: (*revision.drawing_pdfs[rel], inspection) for rel, inspection in revision.native_pdf_inspections.items()}
        verify_received_prints = bool(revision.delivery_readbacks and revision.drawing_pdfs)
        restored_digests = {}
        tolerances = {}
        dimensions = {}
        passive_parts = {s.work / rel for rel in revision.documents if is_passive_solidworks_part(
            adapter, rel, revision.references.get(rel) or revision.external.get(rel), names.keys())}
        unload = [*(s.work / rel for rel in reversed(native_order)), *reversed(external_order)]
        try:
            for path in copies:
                version = adapter.file_version(path)
                if version is None or adapter.current_document(path) != path:
                    raise CadError(CAPABILITY_UNSUPPORTED, f"{t.id} cannot continue native file {path.name}")
                decide_open(*version, adapter.cad, adapter.version, path not in passive_parts, self.policy.allow_upgrade_save)
            bound.update(self._bind_source_copies(t, s, copies))
            for path in passive_parts:
                relative = path.relative_to(s.work).as_posix()
                if relative in bound or _sha256(path) != revision.documents[relative]:
                    raise CadError(CHECKS_NOT_PASSED, f"passive SolidWorks component bytes changed for {relative}")
            if verify_received_prints or print_baselines or ordinate_baselines or received_boms or tolerance_baselines or dimension_baselines:
                restored_digests = {relative: _sha256(s.work / relative) for relative in revision.documents}
            measured = {}
            for rel in native_order:
                name = names.get(rel)
                if name is None and rel not in revision.references:
                    continue
                path = s.work / rel
                expected = {(s.work / item).resolve() for item in revision.references.get(rel, ())} | revision.external.get(rel, set())
                if (edit := s.verified_native_edits.get(rel)) and "datums" in edit:
                    self._verify_saved_datum_edit(adapter, path, edit)
                baseline = revision.delivery_readbacks.get(rel)
                tolerance_baseline = tolerance_baselines.get(rel)
                dimension_baseline = dimension_baselines.get(rel)
                if tolerance_baseline is not None:
                    native = adapter.read_cold_tolerance_drawing(path, expected, precision_annotations(tolerance_baseline, frames="native_frames"))
                else:
                    native = (adapter.read_cold_native(path, expected) if baseline is not None or dimension_baseline is not None
                              else adapter.read_native(path))
                actual = {Path(item).resolve() for item in native.get("references", ())}
                if (native.get("source") != "cad" or Path(native.get("file", "")).resolve() != path.resolve()
                        or expected != actual or native.get("unresolved_references") or native.get("dangling")):
                    raise CadError(CHECKS_NOT_PASSED, f"native readback does not match the restored release for {rel}")
                if baseline is not None:
                    verify_restored_content(baseline, native, rel)
                if tolerance_baseline is not None:
                    try:
                        tolerances[rel] = verify_relocated_tolerance(rel, tolerance_baseline, native, restored_digests)
                    except ValueError as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"restored workspace drawing tolerances differ for {rel}", hint=str(exc)) from exc
                if dimension_baseline is not None:
                    try:
                        dimensions[rel] = verify_relocated_drawing_dimensions(
                            rel, dimension_baseline, native, restored_digests, adapter=adapter, path=path, references=expected)
                    except ValueError as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"restored workspace drawing dimensions differ for {rel}", hint=str(exc)) from exc
                if name is not None:
                    if native.get("kind") != native_docs[name]["kind"]:
                        raise CadError(CHECKS_NOT_PASSED, f"native document kind differs from the release for {name}")
                    if name not in native_models:
                        if {docs[dep].resolve() for dep in spec_deps[name]} - expected:
                            raise CadError(CHECKS_NOT_PASSED, f"native document differs from the registered specification for {name}")
                        measured[name] = native
                    elif adapter.delivers_drawing_pdf and native["kind"] == "drawing":
                        archived_pdf = revision.drawing_pdfs.get(rel) if rel in pdfs else revision.drawing_pdfs.get(name)
                        if archived_pdf is None:
                            raise CadError(CHECKS_NOT_PASSED, f"released drawing {name} lacks a verified companion PDF")
                        pdf, digest = archived_pdf
                        expected_pdf = path.with_name(f"{Path(adapter.document_version(path.name)[0]).stem}.pdf")
                        if expected_pdf != s.work / pdf:
                            if expected_pdf.exists():
                                raise CadError(CHECKS_NOT_PASSED, f"companion PDF name collision for {rel}")
                            shutil.copyfile(s.work / pdf, expected_pdf)
                        sheets = adapter.drawing_pdf_sheets(path)
                        if not sheets:
                            raise CadError(CHECKS_NOT_PASSED, f"cannot verify native sheets for {name}")
                        inspection = self._inspect_native_pdf(expected_pdf, sheets, f"restored PDF for {name}")
                        if checks := ordinate_baselines.get(rel):
                            inspection["ordinate_print_checks"] = verify_ordinate_print_replay(expected_pdf, checks)
                        pdfs[rel] = expected_pdf.relative_to(s.work).as_posix(), digest, inspection
            for name in reusable:
                spec, native = revision.specs[name], measured[name]
                extra = {"placeholder_instances": native["placeholder_instances"]} if native.get("placeholder_instances") else {}
                saved = BuildResult(docs[name], {"status": revision.regen[name], "errors": [], "warnings": []}, native, extra)
                result = self._build_model(s, t, models, spec, restored=saved)
                if not result["rules"]["passed"]:
                    raise CadError(CHECKS_NOT_PASSED, f"restored specification for {name} failed engineering checks",
                                   hint=str(result["rules"]["findings"]))
        finally:
            adapter.unload_generated(unload)
        self._verify_external_snapshot(outside)
        prints = {}
        if verify_received_prints or print_baselines or ordinate_baselines:
            try:
                companions = revision.drawing_companions
                if not verify_received_prints:
                    companions = {rel: companions[rel] for rel in print_baselines.keys() | ordinate_baselines.keys()}
                prints = verify_drawing_prints(adapter, s.work, revision.references, restored_digests, companions,
                                               native_prints=print_baselines, ordinate_prints=ordinate_baselines,
                                               external=revision.external, outside=outside)
            except (ValueError, OSError) as exc:
                origin = "the received delivery" if verify_received_prints else "the archived revision"
                raise CadError(CHECKS_NOT_PASSED, f"restored workspace drawing prints differ from {origin}",
                               hint=str(exc)) from exc
            for rel in print_baselines:
                if (name := names[rel]) in models:
                    measured_print = prints[rel]["native_print_verification"]
                    models[name].extra["native_print_layout"] = {key: measured_print[key] for key in ("sheet_size_mm", "projection", "views")}
        boms = {}
        if received_boms:
            try:
                boms = verify_delivered_boms(adapter, s.work, revision.references, restored_digests, received_boms,
                                             workbook_root=workbook_root)
            except (ValueError, OSError, CadError) as exc:
                raise CadError(CHECKS_NOT_PASSED, "restored workspace assembly BOM differs from the received delivery",
                               hint=str(exc)) from exc
        if prints:
            self._verify_external_snapshot(outside)
        checked_drawing_inputs = {name: digest for proof in (*tolerances.values(), *dimensions.values(), *prints.values())
                                  for name, digest in proof["native_sha256"].items()}
        for name, digest in checked_drawing_inputs.items():
            path = s.work / name
            if not path.is_file() or _sha256(path) != digest or adapter.current_document(path) != path:
                raise CadError(CHECKS_NOT_PASSED, f"restored drawing input changed during native verification for {name}")
        for relative, proof in revision.verified_flat_dxfs.items():
            model = models[names[relative]]
            dxf = workbook_root / proof["file"]
            dxf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(revision.path / proof["file"], dxf)
            if (_sha256(dxf) != proof["sha256"] or _sha256(model.file) != proof["source_sha256"]
                    or adapter.current_document(model.file) != model.file):
                raise CadError(CHECKS_NOT_PASSED, f"restored DXF or source part changed for {relative}")
            model.extra["sheet_metal_dxf"] = {**proof, "file": str(dxf), "source_file": str(model.file)}
        s.restored_native_models.update(native_models)
        for relative, (pdf, digest, inspection) in pdfs.items():
            inputs = self._reference_closure(relative, revision.references) | {relative}
            direct = {ref for owner in inputs for ref in revision.external.get(owner, ())}
            s.restored_native_pdfs[relative] = {
                "file": relative, "exports": [str(s.work / pdf)], "pdf_inspection": {**inspection, "sha256": digest},
                "pdf_native_sha256": {filename: _sha256(s.work / filename) for filename in inputs},
                **({"pdf_external_sha256": {str(ref): outside.digests[ref] for ref in outside.reachable(direct)}}
                   if outside is not None else {}),
            }
        return prints, boms, tolerances, dimensions

    def change_status(self) -> dict[str, Any]:
        s = self._session()
        native = self._continued_native_models(s, self._target(s.target_id).adapter)
        return {"ok": True, "change_id": s.id, "project": s.project, "target": s.target_id,
                "checkpoints": list(enumerate(s.checkpoints)), "models": [m.brief() for m in self._models().values()],
                "model_dir": str(s.work), "export_dir": str(s.out),
                **({"output_dir": str(s.output_dir)} if s.output_dir else {}),
                "gates": self._gates(), "committed": s.committed,
                **({"restored_native_models": native} if native else {}),
                **({"base_delivery": s.base_delivery} if s.base_delivery is not None else {}),
                **({"base_revision": s.base_revision} if s.base_revision is not None else {})}

    def checkpoint(self, label: str = "") -> dict[str, Any]:
        s = self._session()
        with self._target(s.target_id).lock:
            n = self._checkpoint(s, label)
            s.log("checkpoint", {"n": n, "label": label})
        return {"ok": True, "checkpoint": n}

    def _checkpoint(self, s: ChangeSession, label: str) -> int:
        models = deepcopy(self.models[s.id])
        n = s.checkpoint(label)
        self.model_checkpoints[s.id].append(models)
        return n

    def rollback(self, to: int = 0) -> dict[str, Any]:
        s = self._session()
        t = self._target(s.target_id)
        with t.lock:
            return self._restore_checkpoint(s, t, to)

    def _restore_checkpoint(self, s: ChangeSession, t: Target, to: int,
                            paths: list[Path] | None = None) -> dict[str, Any]:
        checkpoints = self.model_checkpoints[s.id]
        if not 0 <= to < len(checkpoints):
            raise CadError(SPEC_INVALID, f"checkpoint {to} does not exist", hint=f"0..{len(checkpoints) - 1}")
        restored = deepcopy(checkpoints[to])
        if paths is None:
            t.adapter.close_all()
        else:
            t.adapter.unload_for_rollback([t.adapter.current_document(path) or path for path in paths])
        s.rollback(to)
        self.models[s.id] = restored
        del checkpoints[to + 1:]
        s.placeholders = {name: path for name, path in s.placeholders.items() if path.is_file()}
        return {"ok": True, "rolled_back_to": to, "models": [m.brief() for m in restored.values()]}

    # ---------------- build ----------------
    def _learned_drawing_defaults(self, spec):
        """用户在桌面程序里设置的图纸信息，再加已确认的学习结果（spec 没写的未注公差、标题栏固定字段）。"""
        chosen = {}
        if self.drawing_info_file is not None:
            from ..drawing_info import DrawingInfo

            spec, chosen = DrawingInfo.load(self.drawing_info_file).apply(spec)
        defaults = self.learned.drawing_defaults() if self.learned is not None else {}
        update, applied = {}, {}
        for key in ("general_tolerance", "general_geometric_tolerance"):
            if spec.tolerance_reference is None and key in defaults and key not in spec.model_fields_set:
                update[key] = applied[key] = defaults[key]
        missing = {k: v for k, v in defaults.get("title_block", {}).items() if k not in spec.title_block}
        if spec.title_block.get("designer") == "AI":
            missing = {k: v for k, v in missing.items() if k.strip().casefold() not in SIGNATURE_KEYS}
        if missing:
            update["title_block"] = {**missing, **spec.title_block}
            applied["title_block"] = missing
        if chosen:
            applied["drawing_info"] = chosen
        return (spec.model_copy(update=update) if update else spec), applied

    def build(self, spec: PartSpec | AssemblySpec | DrawingSpec, *, include_casting_blank: bool = True) -> dict[str, Any]:
        s = self._session()
        applied = {}
        if spec.kind == "drawing":
            spec, applied = self._learned_drawing_defaults(spec)
        result = self._build(spec, cascade=True)
        # Batch drawings already carry a paged journal. Avoid a second hash and
        # a separate receipt per file on that path.
        target = self._target(s.target_id)
        if (spec.kind == "part" and spec.casting is None and result["regen"]["status"] == "ok"
                and result["rules"]["passed"] and target.adapter.cad == "solidworks"
                and target.adapter.tracks_native_specs and self.drawing_pool.snapshot is None):
            from .part_recovery import save_part

            with target.lock:
                try:
                    model = self.models[s.id][spec.name]
                    if model.regen is not result["regen"] or model.spec != spec:
                        raise ValueError("model changed before recovery receipt")
                    result["part_recovery"] = save_part(s, target, model)
                except (OSError, ValueError, KeyError, TypeError, CadError) as exc:
                    # The CAD build already succeeded. Report the missing receipt independently.
                    result["part_recovery_unavailable"] = str(exc)
        if applied:
            result["learned_defaults"] = applied
        # 铸件：零件建好后自动生成/更新毛坯件；零件图建好后自动出毛坯图
        if spec.kind == "part" and spec.casting is not None and spec.casting.blank_of is None:
            from .. import casting
            bdict, info = casting.blank_spec(spec, self._models()[spec.name].resolved)
            b = self._build(PartSpec.model_validate(bdict), cascade=True)
            result["blank"] = {"name": b["name"], "part_no": bdict["part_no"], "summary": b["summary"],
                               "rules": b["rules"], **info}
        elif spec.kind == "drawing" and include_casting_blank:
            m = self._models().get(spec.model)
            cast = getattr(m.resolved, "casting", None) if m else None
            if cast and not cast.get("blank"):
                bd = spec.model_copy(update={"model": f"{spec.model}_BLANK", "name": None})
                b = self._build(bd, cascade=True)
                result["blank_drawing"] = {"name": b["name"], "sheet": b["sheet"], "rules": b["rules"]}
        s.log(f"build_{spec.kind}", {"name": self._name_of(spec)},
              {k: result[k] for k in ("regen", "rules", "tolerance_review", "workspace_bom_properties") if k in result})
        model = self._models().get(spec.model) if isinstance(spec, DrawingSpec) else None
        result["workflow_topics"] = list(advice(spec, self.library, drawing_model=model.spec if model else None).topics)
        if spec.kind == "drawing" and result.get("drawing_pdf_inspection"):
            from ..drawing_review import build_previews

            try:
                result["build_preview"] = build_previews(s, result)
            except (ImportError, OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                # The CAD build committed already. Never suggest an earlier print as a fallback.
                result["build_preview"] = dict(status="unavailable", reason=str(exc), pages=[])
        return result

    def build_missing_part_drawings(self, names: list[str] | None = None, overrides: list[DrawingSpec] | None = None,
                                    *, dry_run: bool = False, ai_authored: bool = False) -> dict[str, Any]:
        return self._build_missing_drawings(names, overrides, include_assemblies=False, include_subassemblies=False,
                                            dry_run=dry_run, ai_authored=ai_authored)

    def build_missing_drawings(self, names: list[str] | None = None, overrides: list[DrawingSpec] | None = None,
                               *, include_subassemblies: bool = False, dry_run: bool = False,
                               ai_authored: bool = False, quantity_per_assembly: bool = False) -> dict[str, Any]:
        return self._build_missing_drawings(names, overrides, include_assemblies=True,
                                            include_subassemblies=include_subassemblies, dry_run=dry_run,
                                            ai_authored=ai_authored, quantity_per_assembly=quantity_per_assembly)

    def _build_missing_drawings(self, names: list[str] | None, overrides: list[DrawingSpec] | None, *,
                                include_assemblies: bool, include_subassemblies: bool, dry_run: bool,
                                ai_authored: bool, quantity_per_assembly: bool = False) -> dict[str, Any]:
        s = self._session()
        t = self._target(s.target_id)
        adapter = t.adapter
        operation = "build_missing_drawings" if include_assemblies else "build_missing_part_drawings"
        with t.lock:
            if self._session() is not s:
                raise CadError(NO_CHANGE_SESSION, "the current change session switched before building missing drawings")
            models = self.models[s.id]
            dependencies = {name: model.deps for name, model in models.items()}
            parts = {name for name, model in models.items()
                     if model.kind == "part" and model.spec.category not in {"purchased", "standard"}}
            scope = None
            if names is not None:
                scope = set()
                for name in names:
                    model = self._get(name, session=s)
                    if model.kind not in {"part", "assembly"}:
                        raise CadError(SPEC_INVALID, f"{name!r} is not a registered part or assembly")
                    model.require_current()
                    scope |= {name} | self._reference_closure(name, dependencies)
                scope.update(name for name in parts
                             if (casting := models[name].spec.casting) and casting.blank_of in scope)
                parts &= scope

            assemblies = set()
            if include_assemblies:
                assembly_models = {name: model for name, model in models.items() if model.kind == "assembly"}
                if include_subassemblies:
                    assemblies = set(assembly_models) if scope is None else assembly_models.keys() & scope
                elif names is None:
                    assemblies = self._top_level_assemblies(assembly_models)
                else:
                    assemblies = assembly_models.keys() & set(names)

            custom = {}
            for spec in overrides or ():
                if spec.model not in parts and spec.model not in assemblies:
                    subject = "fabricated part or assembly" if include_assemblies else "fabricated part"
                    raise CadError(SPEC_INVALID, f"{spec.model!r} is not a registered {subject} in scope")
                if spec.model in custom:
                    raise CadError(SPEC_INVALID, f"multiple drawing overrides for {spec.model!r}")
                custom[spec.model] = spec

            quantities = {}
            if quantity_per_assembly:
                if not names or len(names) != 1 or names[0] not in assemblies:
                    raise CadError(SPEC_INVALID, "quantity_per_assembly requires exactly one registered assembly")
                root = names[0]
                quantities = {root: 1}
                # Parents first, so a shared subassembly has its full multiplier when visited.
                graph = {key: dependencies[key] for key in scope}
                for key in reversed(list(TopologicalSorter(graph).static_order())):
                    if key not in quantities:
                        continue
                    current = models[key]
                    current.require_current()
                    if (current.edited_outside_spec or current.regen["status"] == "errors"
                            or not current.file.is_file()
                            or (adapter.tracks_native_specs and current.spec_basis_sha256 != _sha256(current.file))):
                        raise CadError(CHECKS_NOT_PASSED, f"cannot count stale model {key!r}")
                    if current.kind == "assembly":
                        for instance in current.resolved.instances:
                            kind, _, child = instance.source.source.partition(":")
                            if kind in {"part", "asm"}:
                                quantities[child] = quantities.get(child, 0) + quantities[key]

            missing_parts, missing_assemblies = self._missing_work_drawings(assemblies)
            if scope is not None:
                missing_parts = [row for row in missing_parts if row["name"] in scope]
            occupied_names = {name.casefold() for name in models.keys() | s.restored_native_models.keys()}
            files = sorted(s.work.iterdir())
            planned, skipped, drawing_names, blocked_models = {}, [], {}, {}
            for row in [*missing_parts, *missing_assemblies]:
                model_name = row["name"]
                if model_name not in parts and model_name not in assemblies:
                    skipped.append({**row, "reason": "native_part_spec_required"})
                    continue
                model = models[model_name]
                spec = custom.get(model_name) or DrawingSpec(model=model_name)
                if ai_authored:
                    spec = spec.for_ai()
                name = self._name_of(spec)
                key = name.casefold()
                if key in drawing_names:
                    raise CadError(SPEC_INVALID, f"multiple planned drawings use {name!r}")
                drawing_names[key] = model.kind
                required = {model_name} | self._reference_closure(model_name, dependencies)
                for dependency in required - blocked_models.keys():
                    item = models.get(dependency)
                    blocked_models[dependency] = (item is None or item.needs_rebuild or item.edited_outside_spec
                                                  or not item.file.is_file() or item.regen["status"] == "errors"
                                                  or not rules.summarize(item.findings)["passed"]
                                                  or (adapter.tracks_native_specs and item.spec_basis_sha256 != _sha256(item.file))
                                                  or (adapter.document_version(item.file.name)[1] > 0
                                                      and adapter.current_document(item.file) != item.file))
                if blocked := sorted(dependency for dependency in required if blocked_models[dependency]):
                    skipped.append({**row, "reason": f"{model.kind}_spec_or_model_needs_update",
                                    **({"blocking_models": blocked} if model.kind == "assembly" else {})})
                    continue
                existing_file = next((path for path in files if path.name.casefold().startswith(f"{key}.")), None)
                if existing_file is None and isinstance(adapter, MockAdapter) and model.kind == "assembly":
                    existing_file = next((path for path in files if path.suffix.casefold() == ".svg"
                                          and self._preview_page_owner(path.stem.casefold()) == key), None)
                if key in occupied_names or existing_file is not None:
                    skipped.append({**row, "reason": "drawing_name_in_use", "drawing": name,
                                    **({"existing_file": str(existing_file)} if existing_file is not None else {})})
                    continue
                if quantity_per_assembly:
                    if model_name not in quantities:
                        raise CadError(SPEC_INVALID, f"no installed quantity for {model_name!r}")
                    qty = str(quantities[model_name])
                    for key, value in spec.title_block.items():
                        if key.strip().casefold() in {"quantity", "数量"} and (key != "Quantity" or value.strip() != qty):
                            raise CadError(SPEC_INVALID, f"{model_name!r} title quantity conflicts with {qty} per {root}")
                    spec = spec.model_copy(update={"title_block": {**spec.title_block, "Quantity": qty}})
                planned[model_name] = spec

            if isinstance(adapter, MockAdapter) and include_assemblies:
                planned_names = {self._name_of(spec).casefold() for spec in planned.values()}
                for key in planned_names:
                    owner = self._preview_page_owner(key)
                    if owner in planned_names and drawing_names[owner] == "assembly":
                        raise CadError(SPEC_INVALID, f"planned drawing {key!r} shares the preview pages of {owner!r}")

            effective = {model: self._learned_drawing_defaults(spec)[0] for model, spec in planned.items()}
            result = {"ok": True, "dry_run": dry_run,
                      "planned": [{"model": model_name, "name": self._name_of(spec),
                                   "spec": spec.model_dump(mode="json", exclude_unset=True)}
                                  for model_name, spec in effective.items()],
                      "created": {}, "skipped": skipped, "missing_part_drawings": missing_parts,
                      "invalid_registered_drawings": invalid_registered_drawings(models, parts | assemblies),
                      **({"missing_assembly_drawings": missing_assemblies} if include_assemblies else {})}
            if quantity_per_assembly:
                result["quantity_basis"] = dict(root=root, registered_instances=quantities,
                                                title_print_verified=False)
            if dry_run or not planned:
                result["external_drawing_checks"] = external_drawing_checks(s, models, scope)
            if dry_run:
                # Use the same specification-only path as parameter previews. The actual
                # CAD template and printed geometry still require a native build.
                checks = {}
                preview_models = models.copy()
                for model, spec in effective.items():
                    path = s.work / f"{self._name_of(spec)}{adapter.ext['drawing']}"
                    draft = BuildResult(path, {"status": "planned", "errors": [], "warnings": []})
                    try:
                        preview = self._build_model(s, t, preview_models, spec, restored=draft)
                    except CadError as exc:
                        checks[model] = exc.to_dict()
                    else:
                        checks[model] = {k: preview[k] for k in ("ok", "sheet", "scale", "views", "dimensions", "rules")}
                return {**result, "check_level": "specification", "layout_checks": checks}
            if not planned:
                return result

            checkpoint = self._checkpoint(s, "before building missing drawings")
            created = {}
            paths = []
            try:
                for model_name, spec in planned.items():
                    paths.append(s.work / f"{self._name_of(spec)}{adapter.ext['drawing']}")
                    drawing = self.build(spec, include_casting_blank=False)
                    paths[-1] = Path(drawing["file"])
                    self._check_rebuild(drawing)
                    adapter.unload_generated([paths[-1]])
                    created[model_name] = drawing
                result["external_drawing_checks"] = external_drawing_checks(s, self.models[s.id], scope)
                s.log(operation, {"names": names}, {"created": list(created), "checkpoint": checkpoint})
            except Exception as exc:
                try:
                    self._restore_checkpoint(s, t, checkpoint, paths)
                except Exception as restore_error:
                    raise CadError(NATIVE_ERROR, f"{exc}. Drawing checkpoint {checkpoint} restoration failed: {restore_error}") from restore_error
                raise
            result.update(rollback_to=checkpoint, created=created)
            for key in ("missing_part_drawings", "missing_assembly_drawings"):
                if key in result:
                    result[key] = [row for row in result[key] if row["name"] not in created]
            return result

    @staticmethod
    def _preview_page_owner(stem: str) -> str | None:
        owner, separator, page = stem.rpartition("_")
        return owner if separator and page.isascii() and page.isdecimal() else None

    @staticmethod
    def _top_level_assemblies(assemblies: dict[str, Model]) -> set[str]:
        return assemblies.keys() - {dependency for model in assemblies.values() for dependency in model.deps}

    @staticmethod
    def _name_of(spec) -> str:
        name = spec.name if spec.kind != "drawing" else (spec.name or f"{spec.model}_DRW")
        reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved()
        if not _component(name) or reserved or name.endswith((".", " ")) or any(ord(char) < 32 for char in name):
            raise CadError(SPEC_INVALID, f"invalid {spec.kind} filename {name!r}")
        return name

    @staticmethod
    def _spec_dependencies(spec) -> set[str]:
        if spec.kind == "assembly":
            return {c.source.split(":", 1)[1] for c in spec.components if c.source.startswith(("part:", "asm:"))}
        return {spec.model} if spec.kind == "drawing" else set()

    @staticmethod
    def _project_links(models, updates, *, replacement=None):
        from ..parameter_links import expand_updates

        specs = {name: model.spec for name, model in models.items() if model.kind != "drawing"}
        if replacement is not None:
            specs[replacement.name] = replacement
        links = [link for spec in specs.values() if spec.kind == "assembly" for link in spec.parameter_links]
        if not links:
            return updates, []
        return expand_updates({name: spec.parameters for name, spec in specs.items()}, updates, links)

    def _build(self, spec, cascade: bool, *, session: ChangeSession | None = None) -> dict[str, Any]:
        """构建；失败时把这次的操作记录移出工作区，不让它随发布带出。"""
        s = session or self._session()

        def logs() -> dict[Path, int]:
            return {p: p.stat().st_mtime_ns for p in s.work.rglob("*.oplog.json")}

        before = logs()
        try:
            return self._build_checked(spec, cascade, session=session)
        except CadError as exc:
            for path, modified in logs().items():
                if before.get(path) != modified:
                    kept = s.out / "failed-logs" / path.name
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    path.replace(kept)
                    exc.hint = exc.hint and exc.hint.replace(str(path), str(kept))
            raise

    def _build_checked(self, spec, cascade: bool, *, session: ChangeSession | None = None) -> dict[str, Any]:
        s = session or self._session()
        t = self._target(s.target_id)
        models = self.models[s.id]
        name = self._name_of(spec)
        with t.lock:
            existing = models.get(name)
            if existing is None and name not in s.restored_native_models:
                folded = name.casefold()
                if any(k.casefold() == folded for group in (models, s.restored_native_models) for k in group):
                    raise CadError(SPEC_INVALID, f"document name differs only in case: {name!r}")
            if spec.kind != "drawing":
                self._project_links(models, {}, replacement=spec)
            native = s.restored_native_models.get(name) if existing is None else None
            existing_kind = existing.kind if existing else native["kind"] if native else None
            if existing_kind and existing_kind != spec.kind:
                raise CadError(SPEC_INVALID, f"name {name!r} already used by a {existing_kind}")
            dependents = self._dependent_models(name, models) if existing and cascade else []
            # Avoid modifying the master when an already-known assembly rebuild
            # cannot fit. Each dependent is checked again at its own boundary.
            if spec.kind == "part" and any(m.kind == "assembly" for m in dependents):
                self.drawing_pool.require_build_headroom(t.adapter, s, name, assembly=True)
            affected = [existing, *dependents] if existing else []
            previous_drawing = None
            if (existing is not None and spec.kind == "drawing" and t.adapter.cad == "solidworks"
                    and not existing.needs_rebuild and existing.file.is_file()
                    and (master := models.get(spec.model)) is not None and master.kind == "assembly"):
                previous_drawing = _sha256(existing.file)

            def prepare() -> None:
                if native is not None:
                    path = s.work / native["file"]
                    path = t.adapter.current_document(path) or path
                    order = self._refresh_order(path, self._work_dependencies(t.adapter, session=s))
                    t.adapter.unload_generated([*reversed(order), path])
                else:
                    t.adapter.unload_generated([m.file for m in reversed(affected)])
                for m in affected:
                    m.needs_rebuild = True

            try:
                result = self._build_model(s, t, models, spec, prepare if affected or native is not None else None)
            except Exception:
                if previous_drawing is not None:
                    try:
                        if _sha256(existing.file) == previous_drawing:
                            existing.needs_rebuild = False
                    except OSError:
                        pass
                raise
            for m in dependents:
                self._build_model(s, t, models, m.spec)
            if dependents:
                result["rebuilt_dependents"] = [m.name for m in dependents]
            return result

    @staticmethod
    def _check_rebuild(result):
        name, regen, checks = result["name"], result["regen"], result["rules"]
        if regen["status"] == "errors":
            raise CadError(NATIVE_ERROR, f"native regeneration failed for {name}", hint=str(regen.get("errors", [])))
        if not checks["passed"]:
            raise CadError(CHECKS_NOT_PASSED, f"rebuilt {name} failed engineering checks", hint=str(checks["findings"]))

    @staticmethod
    def _plan_assembly_with_frame(target, spec, model, restored):
        if spec.balloon_children and target.adapter.cad != "solidworks":
            raise CadError(CAPABILITY_UNSUPPORTED, "balloon_children requires SolidWorks")
        configured = target.drawing_frame_left_mm
        saved_left = restored.measured.get("assembly_frame_left_mm") if restored is not None else None
        left = configured if saved_left is None else saved_left
        measure = getattr(target.adapter, "measure_drawing_frame_left", None) if restored is None else None
        measured = {}
        while True:
            plan = plan_assembly_drawing(spec, model, frame_left_mm=left)
            if plan.balloon_view and not target.adapter.supports_balloon_view:
                main_view = spec.model_copy(update={"balloon_view": plan.views[0].type})
                plan = plan_assembly_drawing(main_view, model, frame_left_mm=left)
            key = sheet_template_key(plan.sheet, plan.sheet_size)
            if measure is None or key in measured:
                break
            inset = measured[key] = measure(plan.sheet, plan.sheet_size, plan.projection)
            if inset is None or inset <= left:
                break
            left = inset
        observations = {sheet: inset for sheet, inset in measured.items() if inset is not None}
        evidence = ({"configured_left_mm": configured, "applied_left_mm": left, "observed_sheets": observations}
                    if observations else None)
        return plan, evidence

    def _mounting_targets(self, session, adapter, models, spec, resolved):
        keys = {key for site in spec.mounting_sites for key in (site.tap, site.plate)}
        return self._bore_targets(session, adapter, models, resolved, keys)

    def _insert_targets(self, session, adapter, models, spec, resolved):
        keys = {key for site in spec.insert_sites for key in (site.seat, site.insert)}
        return self._bore_targets(session, adapter, models, resolved, keys, kind="insert")

    def _bore_targets(self, session, adapter, models, resolved, keys, *, kind="mounting"):
        if adapter.capabilities().get(f"build_assembly.{kind}_sites", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify {kind} sites")
        instances = {item.id: item for item in resolved.instances}
        targets = {}
        for key in sorted(keys):
            item = instances.get(key)
            if item is None:
                raise CadError(SPEC_INVALID, f"unknown {kind} instance {key!r}")
            source_kind, _, ref = item.source.source.partition(":")
            if source_kind == "file":
                path = self._work_file(ref, session=session)
            elif source_kind == "part":
                path = models[ref].file
            else:
                raise CadError(SPEC_INVALID, f"{key} must be a registered or workspace part")
            if path.suffix.casefold() != adapter.ext["part"].casefold():
                raise CadError(SPEC_INVALID, f"{key} must reference a native part")
            targets[key] = (path, item.transform, item.source.native_configuration)
        return targets

    def _read_site_inputs(self, session, adapter, path, targets, *, kind="mounting"):
        inputs = self._prepare_native_readback(session, adapter, path)
        if any(file not in inputs.references[path] for file, _, _ in targets.values()):
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} is missing a direct {kind} reference")
        if kind == "port":
            reader = getattr(adapter, "read_port_faces", None)
            if not callable(reader):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read port interfaces")
        elif kind == "groove":
            reader = getattr(adapter, "read_groove_faces", None)
            if not callable(reader):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read trimmed bore boundaries")
        elif kind == "shoulder":
            reader = getattr(adapter, "read_shoulder_faces", None)
            if not callable(reader):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read counterbore shoulders")
        else:
            reader = adapter.read_insert_faces if kind == "insert" else adapter.read_mounting_bores
        parts = reader(path, targets)
        self._verify_working_native_inputs(adapter, inputs, f"checking {kind} bores", session=session)
        return parts, inputs

    def check_mounting_coverage(self, assembly, required):
        if not required:
            raise CadError(SPEC_INVALID, "provide an independent nonempty mounting schedule")
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            report, _ = self._mounting_coverage(session, target.adapter, assembly, required)
            return {"ok": True, **report}

    def _mounting_coverage(self, session, adapter, assembly, required):
        from ..mounting_coverage import check_mounting_coverage

        return self._check_mounting_geometry(session, adapter, assembly, required, "mounting",
                                             lambda model, parts: check_mounting_coverage(
                                                 required, model.spec.mounting_sites, parts))

    def measure_support(self, request, request_sha256, plan_sha256):
        from ..support import check_support

        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            adapter, models = target.adapter, self._models()
            reader = getattr(adapter, "read_support", None)
            if not callable(reader):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot measure support assemblies")
            name = request.project
            model = self._get(name, session=session)
            parts = {role: self._get(name + suffix, session=session)
                     for role, suffix in (("bottom", "Bottom"), ("top", "Top"), ("spacer", "Post"))}
            if (model.kind != "assembly" or model.edited_outside_spec
                    or any(p.kind != "part" or p.edited_outside_spec for p in parts.values())):
                raise CadError(SPEC_INVALID, "expected the registered support assembly and three current parts")
            self._require_review_model_inputs(adapter, name, models, {k: m.deps for k, m in models.items()})
            inputs = self._prepare_native_readback(session, adapter, model.file)
            paths = {p.file for p in parts.values()}
            if (len(paths) != 3 or paths != inputs.references.get(model.file)
                    or any(not p.is_relative_to(session.work) or inputs.references.get(p) for p in paths)):
                raise CadError(CHECKS_NOT_PASSED, "unexpected support reference set")
            expected = {p.file: (role, inputs.native_sha256[p.file.relative_to(session.work).as_posix()])
                        for role, p in parts.items()}
            try:
                records = reader(model.file, expected)
            except (TypeError, ValueError, KeyError, IndexError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"support readback failed: {exc}") from exc
            self._verify_working_native_inputs(adapter, inputs, "measuring support assembly", session=session)
            report = check_support(request, request_sha256, plan_sha256, **records)
            return dict(ok=True, **report, native_sha256=inputs.native_sha256, measurements=records)

    def check_counterbore_shoulders(self, assembly, required):
        from ..counterbore import check_shoulders

        if not required or any(site.hole_type != "counterbore" for site in required):
            raise CadError(SPEC_INVALID, "provide a nonempty counterbore schedule")
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            report, _ = self._check_mounting_geometry(session, target.adapter, assembly, required, "shoulder",
                                                       lambda _, parts: check_shoulders(required, parts))
            return {"ok": True, **report}

    def _check_mounting_geometry(self, session, adapter, assembly, required, kind, evaluate):
        from hashlib import sha256

        model, models = self._get(assembly, session=session), self.models[session.id]
        if model.kind != "assembly" or model.edited_outside_spec:
            raise CadError(SPEC_INVALID, "expected a registered assembly with a current specification")
        self._require_review_model_inputs(adapter, assembly, models, {k: m.deps for k, m in models.items()})
        keys = {key for site in required for key in (site.tap, site.plate)}
        targets = self._bore_targets(session, adapter, models, model.resolved, keys)
        read_kind = self._mounting_read_kind(required, kind)
        parts, inputs = self._read_site_inputs(session, adapter, model.file, targets, kind=read_kind)
        try:
            result = evaluate(model, parts)
        except (KeyError, ValueError, TypeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot verify {kind} coverage for {assembly}: {exc}") from exc
        baseline = json.dumps([row["required"] for row in result["sites"]], sort_keys=True, allow_nan=False)
        return {"assembly": assembly, **result, "native_sha256": inputs.native_sha256,
                "requirements_sha256": sha256(baseline.encode()).hexdigest(),
                "occurrences": {key: {"instance": part["instance"], "configuration": part["configuration"]}
                                for key, part in parts.items()}}, inputs

    def _project_mounting_checks(self, session, adapter, *, snapshots=None):
        checks = {}
        for baseline in session.policy.mounting_for(session.project):
            name = baseline.assembly
            row = checks[name] = {"baseline": baseline.model_dump(mode="json"), "passed": False}
            try:
                model = self.models[session.id].get(name)
                if model is None or model.kind != "assembly" or model.spec.part_no != baseline.part_no:
                    raise CadError(CHECKS_NOT_PASSED, f"expected registered assembly {name} ({baseline.part_no})")
                proof, inputs = self._mounting_coverage(session, adapter, name, baseline.required)
                if snapshots is not None:
                    snapshots.append(inputs)
                row.update(proof)
                differences = {key: actual.get("configuration") for key, actual in proof["occurrences"].items()
                               if actual.get("configuration") != baseline.configurations.get(key)}
                if differences:
                    row.update(passed=False, configuration_mismatches=differences)
            except (CadError, OSError, ValueError) as exc:
                row.update(self._review_check_failed(exc))
        return checks

    @staticmethod
    def _mounting_read_kind(sites, kind):
        if kind == "insert":
            return kind
        if any(site.clearance_groove for site in sites):
            return "groove"
        return "shoulder" if any(site.drill_profile for site in sites) else kind

    def _measure_sites(self, session, adapter, path, sites, targets, *, kind="mounting"):
        if kind == "insert":
            from ..seated_insert import check
        else:
            from ..stepped_joint import check
        read_kind = self._mounting_read_kind(sites, kind)
        parts, inputs = self._read_site_inputs(session, adapter, path, targets, kind=read_kind)
        try:
            result = check({"parts": parts, "sites": [site.model_dump(mode="json") for site in sites]})
        except (KeyError, ValueError, TypeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"invalid {kind} evidence for {path.name}: {exc}") from exc
        result["status"] = "verified" if result["matched"] == result["total"] else "failed"
        result["native_sha256"] = inputs.native_sha256
        result["occurrences"] = {key: {"instance": part["instance"], "configuration": part["configuration"]}
                                 for key, part in parts.items()}
        return result

    def _require_sites(self, session, adapter, models, model, kind):
        model.require_current()
        if adapter.tracks_native_specs and (model.edited_outside_spec or _sha256(model.file) != model.spec_basis_sha256):
            raise CadError(CHECKS_NOT_PASSED, f"rebuild {model.name} before checking its {kind} sites")
        if kind == "insert":
            targets = self._insert_targets(session, adapter, models, model.spec, model.resolved)
            sites = model.spec.insert_sites
            hint = "核对孔底、嵌件端面、轴线、入口倒角和端圆角。重建后复核间隙和凸出量"
        else:
            targets = self._mounting_targets(session, adapter, models, model.spec, model.resolved)
            sites = model.spec.mounting_sites
            hint = "对照原版检查孔位、方向及深度。若有 rejected_walls，先查孔口基准、让位槽和交叉孔，再重建装配复核"
        proof = self._measure_sites(session, adapter, model.file, sites, targets, kind=kind)
        if proof["status"] != "verified":
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} matched {proof['matched']}/{proof['total']} {kind} sites",
                           details={kind: proof}, hint=hint)
        return proof

    def _check_planned_references(self, session, models, deps):
        pending, seen, checked = list(deps), set(), {}
        while pending:
            name = pending.pop()
            if name in seen or name not in models:
                continue
            seen.add(name)
            model = models[name]
            if model.kind != "assembly":
                continue
            pending.extend(model.deps)
            for component in model.spec.components:
                if not (expected := component.expected_native):
                    continue
                path = self._work_file(component.source.removeprefix("file:"), session=session)
                if path not in checked:
                    checked[path] = _sha256(path)
                if checked[path] != expected.sha256:
                    raise CadError(CHECKS_NOT_PASSED, f"{name}/{component.id}: planned native reference changed")

    def _build_model(self, s, t, models, spec, prepare=None, *, restored: BuildResult | None = None,
                     plate_drawing: Path | None = None,
                     plate_baseline: PlateDrawingBaseline | None = None,
                     recovering_queue: bool = False, planned_files=None) -> dict[str, Any]:
        if recovering_queue and restored is None:
            raise ValueError("queue recovery requires a saved build")
        name = self._name_of(spec)
        deps = self._spec_dependencies(spec)
        if deps:
            self._check_planned_references(s, models, deps)
        if restored is None:
            assembly = spec.kind == "assembly" or (
                spec.kind == "drawing" and spec.model in models and models[spec.model].kind == "assembly")
            self.drawing_pool.require_build_headroom(t.adapter, s, name, assembly=assembly)
        planning = restored is not None and restored.regen["status"] == "planned"
        if spec.kind == "part":
            if (spec.material_density_kg_m3 is not None
                    and t.adapter.capabilities().get("build_part.material_density", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot apply a specified material density")
            res = resolve_part(spec)
            if res.shaft_end_tapers and t.adapter.cad != "solidworks" and not isinstance(t.adapter, MockAdapter):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot build a specified shaft end taper")
            # 含 Creo 模拟目标：真机建不出的削平面不能在模拟里通过
            if t.adapter.cad == "creo" and any(f["kind"] == "opposed_flats" for f in res.shaft_features):
                raise CadError(CAPABILITY_UNSUPPORTED, "creo 不支持轴的对边削平面（扳手平面/削边销），请改用 SolidWorks 目标")
            if t.adapter.cad not in ("solidworks", "mock") and any(h.drill_point_depth for h in res.holes):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot build a specified drill-point angle")
            if t.adapter.cad not in ("solidworks", "mock") and any(pk.get("entry_flare") for pk in res.pockets):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot build a flared pocket entrance")
            findings = rules.check_part(res)
            seat_errors = [f for f in findings if f["rule"] == "seat_fit" and f["severity"] == "error"]
            if seat_errors:
                raise CadError(CHECKS_NOT_PASSED, f"{spec.name} failed cylinder seat checks",
                               details={"errors": seat_errors})
            if spec.casting is not None and spec.casting.blank_of is None:
                from .. import casting
                findings += casting.check(spec, res)
            if prepare is not None:
                prepare()
            br = restored if restored is not None else t.adapter.build_part(spec, res, s.work)
            mass_check = self._mass_check(res.mass_kg, br.measured)
            if mass_check:
                findings.append(mass_check)
            out = {"summary": res.summary()}
            if balance := mass_balance(res, br.measured):
                out["mass_balance"] = balance
                if balance["status"] == "review":
                    findings.append(dict(rule="M002", severity="warning", target="material",
                                         message=f"{res.material} 映射为 {balance['native_material']}，"
                                                 f"CAD 等效密度 {balance['effective_density_kg_m3']:g} kg/m³，"
                                                 f"规格密度 {res.density:g} kg/m³，核对材料库、构型和质量覆盖"))
                elif balance["status"] == "unverified":
                    findings.append(dict(rule="M002", severity="warning", target="material",
                                         message="CAD 质量属性待核，检查质量覆盖、材料、体积与密度回读"))
        elif spec.kind == "assembly":
            if (any(c.place is not None and c.place.mode == "offset_csys" for c in spec.components)
                    and t.adapter.capabilities().get("build_assembly.offset_csys", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} does not support editable offset_csys placements")

            native_sources = {}
            native_files = {}
            source_hashes = {}
            for component in spec.components:
                if not component.source.startswith("file:"):
                    continue
                reference = component.source.removeprefix("file:")
                if Path(reference).is_absolute() or Path(reference).anchor:
                    raise CadError(SPEC_INVALID, "file: components require a path relative to the change workspace")
                path = self._work_file(reference, session=s)
                if path in {model.file for model in models.values()}:
                    raise CadError(SPEC_INVALID, f"use part: or asm: for the registered model {reference}")
                native_files[component.id] = path
                expected = component.expected_native
                if expected and _sha256(path) != expected.sha256:
                    raise CadError(CHECKS_NOT_PASSED, f"{component.id}: native file differs from planned version")
                if component.source not in native_sources:
                    if planning and planned_files is not None:
                        if component.source not in planned_files:
                            raise CadError(SPEC_INVALID, f"missing offline component: {component.source}")
                        source_hashes[path] = _sha256(path)
                        native_sources[component.source] = planned_files[component.source]
                    elif Path(t.adapter.document_version(path.name)[0]).suffix.casefold() == t.adapter.ext["assembly"].casefold():
                        if t.adapter.capabilities().get("build_assembly.workspace_subassembly", "none") == "none":
                            raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} cannot reuse a native workspace subassembly")
                        inputs = self._prepare_native_readback(s, t.adapter, path)
                        if inputs.external.digests:
                            raise CadError(CHECKS_NOT_PASSED, f"{path.name} uses models outside the change workspace",
                                           hint="在开启变更时导入该子装配及完整保存引用")
                        source_hashes.update({s.work / rel: digest for rel, digest in inputs.native_sha256.items()})
                        native_sources[component.source] = t.adapter.read_component_source(path, component.source,
                                                                                            references=inputs.references)
                    else:
                        source_hashes[path] = _sha256(path)
                        native_sources[component.source] = t.adapter.read_component_source(path, component.source)
                if expected:
                    if native_sources[component.source].native_configuration != expected.configuration:
                        raise CadError(CHECKS_NOT_PASSED, f"{component.id}: native configuration differs from plan")
                    if source_hashes.get(path) != expected.sha256 or _sha256(path) != expected.sha256:
                        raise CadError(CHECKS_NOT_PASSED, f"{component.id}: native file changed during readback")

            def source_info(source):
                if source in native_sources:
                    return native_sources[source]
                return self._source_info(source, models)

            res = resolve_assembly(spec, source_info)
            if any(site.notch_fit for site in spec.mounting_sites):
                from .project_mounting import verify_resolved_geometry
                verify_resolved_geometry(spec, res, models)
            if spec.mounting_sites:
                targets = self._mounting_targets(s, t.adapter, models, spec, res)
            if spec.insert_sites:
                inserts = self._insert_targets(s, t.adapter, models, spec, res)
            identities = defaultdict(set)
            for instance in res.instances:
                identities[instance.source.part_no.casefold()].add(instance.source.source)
            for source in native_sources.values():
                if len(identities[source.part_no.casefold()]) != 1:
                    raise CadError(SPEC_INVALID, f"more than one component source uses part number {source.part_no!r}")
            self._check_model_dependencies(name, deps, models)
            if prepare is not None:
                prepare()
            if restored is None:
                files = {c.id: models[c.source.split(":", 1)[1]].file for c in spec.components
                         if c.source.startswith(("part:", "asm:"))}
                files.update(native_files)
                placeholders = self._library_placeholders(t, spec, s, files)
                if any(_sha256(path) != digest for path, digest in source_hashes.items()):
                    raise CadError(CHECKS_NOT_PASSED, "a native workspace component changed during assembly preparation")
                br = t.adapter.build_assembly(spec, res, s.work, files)
            else:
                br = restored
                placeholders = []
            findings, interf = revolve_interference(res, aabb_interference(res))  # 回转件轴线平行：精确判断
            failures = {}
            for dep in deps:
                child = models[dep]
                failed = [f["rule"] for f in child.findings if f["severity"] == "error"]
                if child.regen["status"] == "errors":
                    failed.append("regen")
                failures[dep] = failed
            findings += rules.assembly_tree_findings(
                res, {k: m.resolved for k, m in models.items() if m.kind == "assembly"}, failures)
            findings += [{"rule": "A001", "severity": "warning", "target": f"{i['a']}~{i['b']}",
                          "message": f"包围盒重叠 {i['overlap_mm']} mm（需精确干涉检查确认）"} for i in interf]
            findings += interface_check(spec, source_info)
            findings += fit_gaps(res)
            for g in gear_pairs(res):
                if not g["ok"]:
                    why = (f"模数不同（m{g['m1']:g} / m{g['m2']:g}）" if g["m1"] != g["m2"]
                           else f"中心距 {g['center']:g} ≠ (d1+d2)/2 = {g['expected']:g}")
                    findings.append({"rule": "A006", "severity": "warning", "target": f"{g['a']}~{g['b']}",
                                     "message": f"齿轮啮合不正确：{why}", "hint": "标准中心距 a = m(z1+z2)/2（变位齿轮另算）"})
            out = {"summary": _assembly_with_measured_bounds(res, br.measured).summary(), "bom": res.bom()}
            # Registration at node startup cannot load CAD. The queue remeasures under
            # its assembly budget, including when an assembly sheet was already saved.
            if recovering_queue:
                for kind, sites in (("mounting", spec.mounting_sites), ("insert", spec.insert_sites)):
                    if sites:
                        br.measured[kind] = {"status": "pending", "total": len(sites)}
            if spec.mounting_sites and not (planning or recovering_queue) and br.regen["status"] != "errors":
                proof = self._measure_sites(s, t.adapter, br.path, spec.mounting_sites, targets)
                br.measured["mounting"] = proof
                for site in proof["sites"]:
                    if site["issues"]:
                        hint = ("同轴候选面未通过完整孔壁检查，见 measured.mounting.sites 中的 rejected_walls"
                                if site.get("rejected_walls") else "核对安装基准、孔位、方向及孔径")
                        findings.append({"rule": "A008", "severity": "error", "hint": hint,
                                         "target": f"{site['tap']}~{site['plate']} @ {site['entry_mm']}",
                                         "message": "安装孔壁未唯一匹配 " + ", ".join(site["issues"])})
            if spec.insert_sites and planning:
                from ..insert_plan import check_insert_plan

                rows = check_insert_plan(spec.insert_sites, res, {k: models[k].resolved for k in deps
                                                                if models[k].kind == "part"})
                br.measured["planned_insert_sites"] = rows
                for row in rows:
                    if row["status"] == "mismatch":
                        findings.append({"rule": "A009", "severity": "error",
                                         "target": f"{row['seat']}~{row['insert']}",
                                         "message": "拟议尺寸与贴底要求不符 " + ", ".join(row["issues"]),
                                         "hint": "核对孔深、贴底定位和嵌件端面，预检不读取旧装配的面"})
            elif spec.insert_sites and not recovering_queue and br.regen["status"] != "errors":
                proof = self._measure_sites(s, t.adapter, br.path, spec.insert_sites, inserts, kind="insert")
                br.measured["insert"] = proof
                for site in proof["sites"]:
                    if site["issues"]:
                        findings.append({"rule": "A009", "severity": "error",
                                         "target": f"{site['seat']}~{site['insert']}",
                                         "message": "嵌件贴底检查失败 " + ", ".join(site["issues"]),
                                         "hint": "核对实测端面、孔深、间隙和凸出量，见 measured.insert.sites"})
            for code in placeholders:
                findings.append({"rule": "A002", "severity": "warning", "target": code,
                                 "message": f"标准件库缺少 {code} 的原生模型，已用包络块占位（BOM 编码不变）",
                                 "hint": "使用目标 CAD 支持的标准件库，并提供带 CS_ 基准的原生模型"})
        else:
            if spec.model not in models:
                raise CadError(DOC_NOT_FOUND, f"model {spec.model!r} not built in this session",
                               hint=f"models: {sorted(models)}")
            mm = models[spec.model]
            mm.require_current()
            if (spec.overall_plus_minus_mm
                    and t.adapter.capabilities().get("drawing.overall_plus_minus", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, "target cannot create symmetric overall dimension tolerances")
            if (spec.overall_deviations_mm
                    and t.adapter.capabilities().get("drawing.overall_deviations", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, "target cannot create overall dimension deviations")
            side_cut = isinstance(spec.sections, list) and any(s.view == "top" for s in spec.sections)
            if (side_cut or spec.datum_style != "template") and (mm.kind != "part" or t.adapter.cad != "solidworks"):
                raise CadError(CAPABILITY_UNSUPPORTED, "side-hole sections and square_filled datum tags require a SolidWorks part drawing")
            if spec.assembly_rim is not None and (mm.kind != "assembly" or t.adapter.cad != "solidworks"):
                raise CadError(CAPABILITY_UNSUPPORTED, "assembly_rim requires a SolidWorks assembly drawing")
            if spec.edge_distances and (mm.kind != "part" or t.adapter.cad != "solidworks"):
                raise CadError(CAPABILITY_UNSUPPORTED, "edge_distances requires a SolidWorks part drawing")
            if spec.hole_midplane_offset and (mm.kind != "part" or t.adapter.cad != "solidworks"):
                raise CadError(CAPABILITY_UNSUPPORTED, "hole_midplane_offset requires a SolidWorks part drawing")
            if spec.face_notes and (mm.kind != "part" or t.adapter.capabilities().get("drawing.face_notes", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, "face_notes require a native part drawing with face-attached note support")
            if spec.centered_slot_grid is not None and (mm.kind != "part"
                    or t.adapter.capabilities().get("drawing.centered_slot_grid", "none") == "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, "centered_slot_grid requires native slot center mark support")
            drawing_model = mm.resolved
            frame_inspection = None
            if mm.kind == "part":
                drawing_model = replace(drawing_model, mass_kg=_part_mass_kg(drawing_model, mm.measured))
                if spec.broken_view and not getattr(t.adapter, "supports_broken_view", True):
                    spec = spec.model_copy(update={"broken_view": False})  # 该 CAD 画全长，保证图纸坐标一致
                views, tags = None, {}
                if plate_baseline is not None:
                    views, tags = plate_baseline.views, plate_baseline.hole_tags
                elif plate_drawing is not None:
                    views = t.adapter.plate_drawing_views(plate_drawing)
                elif restored is not None and (bindings := restored.measured.get("hole_table_bindings")):
                    views = restored.measured["plate_drawing_views"]
                    tags = {(row["group"], row["index"]): row["tag"] for row in bindings}
                if views:
                    spec = _drawing_with_views(spec, views)
                drawing_spec = spec.model_copy(update={"hole_table": True}) if tags else spec
                plan = plan_part_drawing(drawing_spec, drawing_model, preserve_views=bool(views),
                                         frame_left_mm=t.part_drawing_frame_left_mm)
                if tags:
                    retain_hole_table_tags(plan, tags)
            elif mm.kind == "assembly":
                if spec.part_left_reserve_mm:
                    raise CadError(SPEC_INVALID, "part_left_reserve_mm requires a part drawing")
                dependencies = {key: item.deps for key, item in models.items()}
                for key in ([] if planning or recovering_queue else sorted({mm.name} | self._reference_closure(mm.name, dependencies))):
                    item = models[key]
                    if item.kind == "assembly" and item.spec.mounting_sites:
                        self._require_sites(s, t.adapter, models, item, "mounting")
                    if item.kind == "assembly" and item.spec.insert_sites:
                        self._require_sites(s, t.adapter, models, item, "insert")
                drawing_model = _assembly_with_measured_bounds(drawing_model, mm.measured)
                drawing_spec = spec
                if mm.extra.get("placeholder_instances"):
                    drawing_spec = spec.model_copy(update={"notes": [*spec.notes, "图中部分标准件以包络示意。"]})
                plan, frame_inspection = self._plan_assembly_with_frame(t, drawing_spec, drawing_model, restored)
            else:
                raise CadError(SPEC_INVALID, "cannot make a drawing of a drawing")
            plan.name = name
            if plan.bom_layout != "above" and not t.adapter.supports_bom_continuation:
                raise CadError(CAPABILITY_UNSUPPORTED,
                               f"{t.adapter.cad} 适配器尚不支持明细表续排/续页：明细表 {len(plan.bom)} 行，"
                               f"{plan.sheet} 标题栏上方只放得下 {bom_capacity_above(plan)} 行",
                               hint="改用更大图幅（sheet），或先按子装配分别出图")
            if prepare is not None:
                prepare()
            if restored is not None:
                br = restored
            elif plate_drawing is not None:
                _check_retained_notes(spec, models[name].resolved, plan)
                evidence = {"baseline": plate_baseline} if plate_baseline is not None else {}
                br = t.adapter.revise_plate_drawing(plate_drawing, plan, mm.file, s.work, drawing_model, **evidence)
            else:
                br = t.adapter.build_drawing(plan, mm.file, s.work, drawing_model)
            if box := br.extra.get("hole_table_box") or br.measured.get("hole_table_box"):
                plan.hole_table_box = box
            res = plan
            tolerance_review = general_tolerances.review(spec)
            findings = [{"target": name, **f} for f in (
                check_drawing(plan, br.extra.get("rendered")) + general_tolerances.spec_findings(spec)
                + general_tolerances.review_findings(tolerance_review))]
            out = {"sheet": plan.sheet, "scale": plan.to_dict()["scale_label"], "views": [v.type for v in plan.views],
                   "dimensions": len(plan.dims), "preview": br.extra.get("preview_svg"),
                   **({"tolerance_review": tolerance_review} if tolerance_review else {}),
                   **({"preview_pages": br.extra["preview_pages"], "bom_layout": plan.bom_layout}
                      if br.extra.get("preview_pages") else {"bom_layout": plan.bom_layout} if plan.bom_layout != "above" else {})}
            if printing := br.extra.get("drawing_pdf_inspection"):
                if t.adapter.cad == "solidworks" and not planning and restored is None:
                    self._check_hole_frame(Path(printing["file"]), plan, printing)
                    self._check_leaders(Path(printing["file"]), plan, printing, review=True)
                out["drawing_pdf"] = printing["file"]
                out["drawing_pdf_inspection"] = printing
            if frame_inspection is not None:
                out["drawing_frame_inspection"] = frame_inspection
            if changes := br.extra.get("workspace_bom_properties"):
                out["workspace_bom_properties"] = changes
        if restored is None:
            _write_spec(s.work / f"{name}.spec.json", spec)
        basis = (_sha256(br.path) if t.adapter.tracks_native_specs and br.regen["status"] in {"ok", "warnings"} else None)
        models[name] = Model(name, spec.kind, spec, res, br.path, deps, br.regen, findings, br.measured, br.extra,
                             spec_basis_sha256=basis)
        summ = rules.summarize(findings)
        if restored is None and spec.kind != "drawing" and br.regen["status"] != "errors" and summ["passed"]:
            new_key = t.adapter.document_key(br.path)
            for relative in tuple(s.verified_native_edits):
                if t.adapter.document_key(s.work / relative) == new_key:
                    del s.verified_native_edits[relative]
        result = {"ok": True, "name": name, "kind": spec.kind, "file": str(br.path), "regen": br.regen,
                  "measured": br.measured, "rules": summ, **out}
        if spec.kind == "assembly" and not planning:
            result = _compact(result, s.work / f"{name}.result.json", res.leaf_count())
        return result

    def _mass_check(self, estimate: float, measured: dict[str, Any]) -> dict[str, Any] | None:
        m = measured.get("mass_kg")
        if m is None or measured.get("source") == "estimate" or estimate <= 0:
            return None
        dev = abs(m - estimate) / estimate
        if dev > self.policy.mass_tolerance:
            return {"rule": "M001", "severity": "warning", "target": "mass",
                    "message": f"CAD 实测质量 {m:.4f} kg 与 spec 估算 {estimate:.4f} kg 偏差 {dev:.1%}，"
                               "检查特征是否按预期生成"}
        return None

    @staticmethod
    def _check_model_dependencies(name: str, deps: set[str], models: dict[str, Model]) -> None:
        pending = list(deps)
        visited: set[str] = set()
        while pending:
            dep = pending.pop()
            if dep == name:
                raise CadError(SPEC_INVALID, f"circular model dependency involving {name!r}")
            if dep not in visited:
                visited.add(dep)
                pending.extend(models[dep].deps)

    @staticmethod
    def _dependent_models(changed: str, models: dict[str, Model]) -> list[Model]:
        """Direct and transitive dependents in build order."""
        return [m for m in CadService._affected_models({changed}, models) if m.name != changed]

    @staticmethod
    def _affected_models(changed: set[str], models: dict[str, Model]) -> list[Model]:
        affected = changed.copy()
        frontier = deque(changed)
        while frontier:
            cur = frontier.popleft()
            for m in models.values():
                if cur in m.deps and m.name not in affected:
                    affected.add(m.name)
                    frontier.append(m.name)
        return CadService._model_build_order({m.name: m for m in models.values() if m.name in affected})

    @staticmethod
    def _revised_inputs(master: Path, dependents: list[Model], dependencies: dict[Path, set[Path]]) -> dict[Path, set[Path]]:
        """Find revised files needed by each dependent in build order."""
        sources = {master: {master}}
        for item in dependents:
            sources[item.file] = {item.file} | {source for ref in dependencies.get(item.file, ()) for source in sources.get(ref, ())}
        return sources

    @staticmethod
    def _model_build_order(pending: dict[str, Model]) -> list[Model]:
        done: list[Model] = []
        while pending:
            ready = [m for m in pending.values() if not m.deps.intersection(pending)]
            if not ready:
                raise CadError(SPEC_INVALID, f"circular model dependencies: {sorted(pending)}")
            for m in ready:
                done.append(m)
                del pending[m.name]
        return done

    def _source_info(self, source: str, models: dict[str, Model] | None = None) -> SourceInfo:
        kind, _, ref = source.partition(":")
        models = self._models() if models is None else models
        if kind == "part":
            if ref not in models or models[ref].kind != "part":
                raise CadError(DOC_NOT_FOUND, f"part {ref!r} not built in this session",
                               hint="先用 cad_build_part 建零件；可用零件：" + str(sorted(n for n, m in models.items() if m.kind == "part")))
            models[ref].require_current()
            p: ResolvedPart = models[ref].resolved
            from ..ir.assembly_resolve import preview_cylinder
            mass = _part_mass_kg(p, models[ref].measured)
            review = source_status(p.properties)
            return SourceInfo(source, "part", p.part_no, p.title, p.material, mass, p.bbox, p.references,
                              bom_kind=part_bom_kind(p.category),
                              plain_block=bool(p.base_type == "extrude" and p.profile and p.profile.shape == "rect"
                                               and not p.profile.data.get("corner_radius")
                                               and isinstance(models[ref].spec, PartSpec) and not models[ref].spec.features
                                               and not models[ref].edited_outside_spec),
                              properties={"surface_treatment": p.surface_treatment or "",
                                          **({"CADMCP_REVIEW": review} if review else {})},
                              mounts={f"CS_{m['name']}": m for m in p.mounts},
                              install_holes=[{"name": h.name, "dia": h.drill, "label": f"{len(h.instances)}×Φ{h.drill:g}",
                                              "pts": [tuple(i.xyz) for i in h.instances]}
                                             for h in p.holes if h.through and h.face in ("top", "bottom")
                                             and len(h.instances) >= 2 and not h.slot],
                              fits=part_fits(p), revolve=part_revolve(p)[0], gears=part_revolve(p)[1],
                              preview_cylinder=None if models[ref].edited_outside_spec else preview_cylinder(p))
        if kind == "asm":
            if ref not in models or models[ref].kind != "assembly":
                raise CadError(DOC_NOT_FOUND, f"assembly {ref!r} not built in this session")
            models[ref].require_current()
            a: ResolvedAssembly = models[ref].resolved
            states = {i.source.properties.get("CADMCP_REVIEW") for i in a.instances} - {None}
            return SourceInfo(source, "assembly", a.part_no, a.title, None, a.mass_kg, a.bbox,
                              {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0.0, 0.0, 0.0), auto=True)},
                              properties={"CADMCP_REVIEW": "hold" if "hold" in states else "review_only"}
                              if states else {},
                              children=list(a.instances), child_extras=[src for src, _, _ in a.extras])
        if kind == "lib":
            lp = self.library.get(ref)
            return SourceInfo(source, lp.category, lp.code + "".join(f"-{k}{v:g}" for k, v in lp.parameters.items()), lp.title, None,
                              lp.mass_kg, lp.bbox, lp.references, model=lp.model, properties=lp.properties,
                              interface_frame=(self.library.items[lp.code].get("mount") or {}).get("frame"),
                              fits=lp.fits, revolve=lp.revolve, threads=lp.threads,
                              standard=lp.vendor if lp.category == "standard" and lp.vendor.upper().startswith(("GB", "JB", "ISO", "DIN"))
                              else "")
        raise CadError(SPEC_INVALID, f"unknown assembly component source {source!r}")

    @staticmethod
    def _registered_native_references(session: ChangeSession, models: dict[str, Model]) -> dict[Path, set[Path]]:
        references = {model.file: {models[child].file for child in model.deps} for model in models.values()}
        for model in models.values():
            if model.kind == "assembly":
                for instance in model.resolved.instances:
                    source = instance.source
                    if not source.source.startswith("file:"):
                        continue
                    root = (session.work / source.source.removeprefix("file:")).resolve()
                    references[model.file].add(root)
                    references.setdefault(root, set())
                    files = {row["name"]: Path(row["file"]) for row in source.native_members if not row["suppressed"]}
                    for name, path in files.items():
                        owner = files.get(name.rpartition("/")[0], root)
                        references.setdefault(owner, set()).add(path)
                        references.setdefault(path, set())
        return references

    def _library_placeholders(self, t: Target, spec, session: ChangeSession, files: dict[str, Path]) -> list[str]:
        """库里没有原生模型的标准件：按包络尺寸生成占位块（带同名 CS_ 基准），保证装配能建出来。"""
        used: set[str] = set()
        for c in spec.components:
            if not c.source.startswith("lib:"):
                continue
            ref = c.source[4:]
            code = ref.partition("?")[0]
            if t.adapter.has_library_item(code):
                continue
            pn, path = self._placeholder(t, ref, session.work, session.placeholders)
            used.add(pn)
            files[c.id] = path
        return sorted(used)

    def _placeholder(self, t: Target, ref: str, work: Path, made: dict[str, Path]) -> tuple[str, Path]:
        lp = self.library.get(ref)
        pn = lp.code + "".join(f"-{k}{v:g}" for k, v in lp.parameters.items())
        if pn not in made or not made[pn].is_file():
            b = lp.bbox
            dz = -b.zmin  # 占位件坐标系 = 库坐标系沿 Z 平移，使块从 z=0 起
            ps = PartSpec.model_validate({
                "name": f"PH_{pn}", "part_no": pn, "title": f"{lp.title}（占位）", "material": "AL6061-T6",
                "category": "purchased",
                "base": {"type": "extrude", "thickness": b.zmax - b.zmin,
                         "profile": {"shape": "rect", "width": b.xmax - b.xmin, "height": b.ymax - b.ymin,
                                     "center": [(b.xmin + b.xmax) / 2, (b.ymin + b.ymax) / 2]}},
                "references": [{"name": n, "origin": [r.origin[0], r.origin[1], r.origin[2] + dz],
                                "rotate": list(r.rotate)}
                               for n, r in lp.references.items() if n.startswith("CS_") and n != "CS_Origin"],
            })
            made[pn] = t.adapter.build_part(ps, resolve_part(ps), work).path
        return pn, made[pn]

    # ---------------- edit ----------------
    def get_model(self, name: str) -> dict[str, Any]:
        m = self._get(name)
        d = {"ok": True, **m.brief(), "spec": json.loads(m.spec.model_dump_json()), "findings": m.findings}
        if m.kind == "part":
            d["summary"] = m.resolved.summary()
        elif m.kind == "assembly":
            d["summary"] = _assembly_with_measured_bounds(m.resolved, m.measured).summary()
            d["bom"] = m.resolved.bom()
            return _compact(d, self._session().out / f"{name}.model.json", m.resolved.leaf_count())
        else:
            d["plan"] = {k: v for k, v in m.resolved.to_dict().items() if k != "dims"}
            d["dimensions"] = [{"view": x.view, "kind": x.kind, "text": x.text, "ref": x.ref} for x in m.resolved.dims]
        return d

    def get_structure(self, name: str, *, path: str = "", depth: int = 1, offset: int = 0, limit: int = 100,
                      query: str = "", kind: str | None = None) -> dict[str, Any]:
        """装配结构树（大装配不一次返回全量）：从 path（实例路径，子装配用 / 分隔，空 = 根）向下 depth 层，
        按深度优先顺序分页（offset/limit）；query 按实例名/代号/名称包含过滤，kind 按 part/assembly/standard/purchased 过滤。
        同时返回整棵树的汇总（各类件数、零件种数、总件数），全量树写入工作区 JSON 文件。"""
        m = self._get(name)
        if m.kind != "assembly":
            raise CadError(SPEC_INVALID, f"{name!r} is a {m.kind}, not an assembly")
        if not 1 <= limit <= 500 or offset < 0 or not 1 <= depth <= 20:
            raise CadError(SPEC_INVALID, "limit must be 1–500, offset ≥ 0, depth 1–20")

        def node(inst, prefix):
            src = inst.source
            d = {"path": f"{prefix}{inst.id}", "id": inst.id, "component": inst.component, "source": src.source,
                 "kind": src.kind, "part_no": src.part_no, "title": src.title}
            if src.kind == "assembly":
                d["children"] = len(src.children)
            return d

        def walk(insts, prefix, level, on_path=True):
            for inst in insts:
                selected = on_path and level >= len(route)
                yield level, inst, prefix, selected
                if inst.source.kind == "assembly" and inst.source.children:
                    follows = selected or (on_path and route[level] is inst)
                    yield from walk(inst.source.children, f"{prefix}{inst.id}/", level + 1, follows)

        roots, route = m.resolved.instances, []
        if path:
            for part in path.strip("/").split("/"):
                inst = next((i for i in roots if i.id == part), None)
                if inst is None or inst.source.kind != "assembly":
                    raise CadError(REF_NOT_FOUND, f"{path!r} is not a sub-assembly instance of {name}",
                                   hint="path 用实例名，子装配逐级用 / 分隔，如 u1/sub2")
                route.append(inst)
                roots = inst.source.children
        q = query.lower()
        base_level = len(route)
        page, distinct = [], set()
        total = subassemblies = 0
        counts: dict[str, int] = {}
        full = self._session().out / f"{name}.structure.json"  # 读操作不改待发布内容
        with _staged_json(full) as stream:
            stream.write("[")
            for index, (level, inst, parent, selected) in enumerate(walk(m.resolved.instances, "", 0)):
                src = inst.source
                if src.kind == "assembly":
                    subassemblies += 1
                # Match flattened() leaf semantics without computing world transforms.
                if src.kind != "assembly" or not src.children:
                    counts[src.kind] = counts.get(src.kind, 0) + 1
                    distinct.add(src.part_no or src.source)
                row = node(inst, parent)
                row["level"] = level
                stream.write(",\n " if index else "\n ")
                stream.write(json.dumps(row, ensure_ascii=False, indent=1).replace("\n", "\n "))
                if not selected or level - base_level >= depth:
                    continue
                if kind is not None and src.kind != kind:
                    continue
                if q and not any(q in (field or "").lower() for field in (inst.id, src.part_no, src.title)):
                    continue
                if offset <= total < offset + limit:
                    row["level"] = level - base_level
                    page.append(row)
                total += 1
            stream.write("\n]" if m.resolved.instances else "]")
        nxt = offset + limit if offset + limit < total else None
        return {"ok": True, "name": name, "path": path, "depth": depth, "total": total, "offset": offset,
                "next_offset": nxt, "nodes": page,
                "summary": {"top_level": len(m.resolved.instances), "parts_total": sum(counts.values()),
                            "by_kind": counts, "distinct_parts": len(distinct), "subassemblies": subassemblies},
                "full_tree_file": str(full)}

    def _get(self, name: str, *, session: ChangeSession | None = None) -> Model:
        s = session or self._session()
        models = self.models[s.id]
        if name not in models:
            native = self._continued_native_models(s, self._target(s.target_id).adapter).get(name)
            if native is not None:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name!r} was restored as a native-only model",
                               hint=f"用 cad_inspect_existing 或 cad_edit_existing 操作 {native['file']}，或登记完整规格")
            raise CadError(DOC_NOT_FOUND, f"model {name!r} not found", hint=f"models: {sorted(models)}")
        return models[name]

    def set_parameters(self, name: str, updates: dict[str, float | str], *, preserve_native: bool = False,
                       dry_run: bool = False, atomic: bool = False) -> dict[str, Any]:
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            m = self._get(name, session=session)
            if m.kind == "drawing":
                raise CadError(SPEC_INVALID, "drawings have no parameters; rebuild with a new DrawingSpec")
            _, links = self._project_links(self.models[session.id], {name: updates})
            if links:
                raise CadError(SPEC_INVALID, "this edit drives linked parameters; use cad_set_project_parameters",
                               hint="用同一批次预检并重建关联零件、装配和工程图")
            current = self._parameter_source(target.adapter, m) if target.adapter.tracks_native_specs else m.file
            spec, changed = self._parameter_update(m, updates)
            if not dry_run and (not atomic or preserve_native):
                m.file = current
            elif preserve_native:
                m = replace(m, file=current)
            if preserve_native:
                if m.kind == "assembly" or m.resolved.base_type == "shaft" or parameterized_coordinate_references(m.spec):
                    res = self._revise_registered_model(session, target, m, spec, dry_run=dry_run,
                                                        updates={name: {k: v["new"] for k, v in changed.items()}})
                else:
                    res = self._revise_plate_thickness(
                        session, target, m, spec, {k: v["new"] for k, v in changed.items()}, dry_run=dry_run)
            elif dry_run or atomic:
                batch = self._change_parameter_specs(session, target, {name: spec}, dry_run=dry_run)
                if dry_run:
                    batch.pop("planned_order")
                    res = {**batch, "name": name, "kind": m.kind}
                else:
                    res = {**batch["models"][name], "applied": True, "rollback_to": batch["rollback_to"]}
                    if batch["rebuilt_dependents"]:
                        res["rebuilt_dependents"] = batch["rebuilt_dependents"]
            else:
                res = self._build(spec, cascade=True, session=session)
            res["changed"] = changed
            if not dry_run:
                session.log("set_parameters", {"name": name, "updates": {k: v["new"] for k, v in changed.items()}},
                            {"rebuilt": res.get("rebuilt_dependents", []),
                             **({"part_datum_verifications": res["part_datum_verifications"]} if "part_datum_verifications" in res else {})})
            return res

    def set_project_parameters(self, updates: dict[str, dict[str, float | str]], *, dry_run: bool = False, preserve_native: bool = False,
                               require_clear_assemblies: bool = False, verify_drawing_pdfs: bool = False,
                               verify_drawing_dimensions: bool = False, verify_sheet_metal_dxfs: bool = False,
                               recalculate_bound: bool = False) -> dict[str, Any]:
        if not updates or any(not values for values in updates.values()):
            raise CadError(SPEC_INVALID, "provide at least one parameter change for each listed model")
        if preserve_native and verify_sheet_metal_dxfs:
            raise CadError(CAPABILITY_UNSUPPORTED, "verified sheet-metal DXFs require a rebuild from the registered specification")
        if preserve_native and recalculate_bound:
            raise CadError(CAPABILITY_UNSUPPORTED, "bound calculation refresh requires a registered specification rebuild")
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            requested = updates
            updates, links = self._project_links(self.models[session.id], requested)
            specs: dict[str, PartSpec | AssemblySpec] = {}
            masters = {}
            changed = {}
            for name, values in updates.items():
                model = self._get(name, session=session)
                if model.kind == "drawing":
                    raise CadError(SPEC_INVALID, "drawings have no parameters; rebuild with a new DrawingSpec")
                if target.adapter.tracks_native_specs:
                    current = self._parameter_source(target.adapter, model)
                    model = replace(model, file=current) if model.file != current else model
                masters[name] = model
                specs[name], changed[name] = self._parameter_update(model, values)
            if preserve_native:
                native_updates = {name: {key: value["new"] for key, value in values.items()} for name, values in changed.items()}
                result = self._revise_registered_parameters(session, target, masters, specs, dry_run=dry_run, updates=native_updates,
                                                            require_clear_assemblies=require_clear_assemblies)
            else:
                result = self._change_parameter_specs(session, target, specs, dry_run=dry_run,
                                                      require_clear_assemblies=require_clear_assemblies,
                                                      verify_drawing_pdfs=verify_drawing_pdfs,
                                                      verify_drawing_dimensions=verify_drawing_dimensions,
                                                      verify_sheet_metal_dxfs=verify_sheet_metal_dxfs,
                                                      recalculate_bound=recalculate_bound)
            if not dry_run and result["applied"]:
                session.log("set_project_parameters", {"updates": updates, "require_clear_assemblies": require_clear_assemblies,
                                                        **({"requested": requested, "linked_changes": links} if links else {}),
                                                        **({"recalculate_bound": True} if recalculate_bound else {}),
                                                        **({"preserve_native": True} if preserve_native else {}),
                                                        **({"verify_drawing_pdfs": True} if verify_drawing_pdfs else {}),
                                                        **({"verify_drawing_dimensions": True} if verify_drawing_dimensions else {}),
                                                        **({"verify_sheet_metal_dxfs": True} if verify_sheet_metal_dxfs else {})},
                            {"rebuilt": result["rebuilt_order"], "rollback_to": result["rollback_to"],
                             **{key: result[key] for key in ("assembly_verification", "assembly_placement_verifications", "drawing_pdfs", "drawing_pdf_inspection",
                                                            "drawing_dimension_verifications", "part_datum_verifications", "sheet_metal_dxfs")
                                if key in result}})
            return {**result, "changed": changed, **({"linked_changes": links} if links else {})}

    @staticmethod
    def _parameter_source(adapter: CadAdapter, model: Model) -> Path:
        current = adapter.current_document(model.file)
        if model.edited_outside_spec or current is None or _sha256(current) != model.spec_basis_sha256:
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} has native changes outside the registered specification",
                           hint="先提交包含原生改动的完整规格，再按参数增量改版")
        return current

    @staticmethod
    def _parameter_update(model: Model, updates: dict[str, float | str]) -> tuple[PartSpec | AssemblySpec, dict]:
        old = model.spec.parameters
        missing = [k for k in updates if k not in old]
        if missing:
            raise CadError(PARAM_NOT_FOUND, f"{model.name} has no parameters {missing}",
                           hint=f"parameters: {dict(old)}；新增参数请用 cad_build_* 提交完整 spec")
        values = {k: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v
                  for k, v in updates.items()}
        data = model.spec.model_dump()
        data["parameters"].update(values)
        if model.kind == "assembly" and model.spec.insert_sites:
            from ..expr import resolve_parameters

            params = resolve_parameters(data["parameters"])
            for site in data["insert_sites"]:
                for dim in ("depth", "length"):
                    if key := site[dim + "_parameter"]:
                        site[dim + "_mm"] = params[key]
        return type(model.spec).model_validate(data), {k: {"old": old[k], "new": v} for k, v in values.items()}

    def _change_parameter_specs(self, session, target, specs: dict[str, PartSpec | AssemblySpec], *, dry_run: bool,
                                require_clear_assemblies: bool = False, verify_drawing_pdfs: bool = False,
                                verify_drawing_dimensions: bool = False, verify_sheet_metal_dxfs: bool = False,
                                recalculate_bound: bool = False):
        models = self.models[session.id]
        affected = self._affected_models(set(specs), models)
        order = [item.name for item in affected]
        dependents = [name for name in order if name not in specs]
        adapter = target.adapter
        assemblies = [item.name for item in affected if require_clear_assemblies and item.kind == "assembly"]
        drawings = [item.name for item in affected if (verify_drawing_pdfs or verify_drawing_dimensions) and item.kind == "drawing"]
        sheet_parts = [item.name for item in affected if verify_sheet_metal_dxfs and item.kind == "part"
                       and item.resolved.base_type == "sheet_metal"]
        if assemblies and (not adapter.verifies_native_edit_interference
                           or adapter.capabilities().get("interference.exact", "none") == "none"):
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot measure interference on a native workspace assembly")
        if drawings and verify_drawing_pdfs and not (adapter.tracks_native_specs and adapter.delivers_drawing_pdf):
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native PDFs for a parameter change")
        if drawings and verify_drawing_dimensions and adapter.capabilities().get("drawing.native_layout", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native drawing dimensions for a parameter change")
        if sheet_parts and (not adapter.tracks_native_specs or adapter.capabilities().get("export.dxf", "none") == "none"):
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native sheet-metal DXFs for a parameter change")
        planned = models.copy()
        for item in affected:
            # Plan without saving CAD files. Imported components are measured from the current working file.
            extra = {k: v for k, v in item.extra.items() if k == "placeholder_instances"}
            proposed = BuildResult(item.file, {"status": "planned", "errors": [], "warnings": []}, extra=extra)
            self._build_model(session, target, planned, specs.get(item.name, item.spec), restored=proposed)
        preview = self._parameter_preview(planned, affected, "specification", roots=specs.keys())
        if recalculate_bound:
            from .bound_calculations import plan_refresh, write_refresh

            refresh = plan_refresh(session.work, models, planned, set(order), self._calculation_report)
            preview["bound_calculations"] = [row.summary() for row in refresh]
            failures = [{"rule": "CALC_REQUIREMENT", "severity": "error", "target": row["name"],
                         "message": f"复算未满足设计要求 {requirement}", "hint": "复核配合极限和已确认的功能要求"}
                        for row in preview["bound_calculations"] for requirement in row["unmet_requirements"]]
            if failures:
                preview["rules"] = rules.summarize(preview["rules"]["findings"] + failures)
                preview["ok"] = False
        if dry_run:
            if require_clear_assemblies:
                preview["planned_interference_checks"] = assemblies
            if verify_drawing_pdfs:
                preview["planned_pdf_checks"] = drawings
            if verify_drawing_dimensions:
                preview["planned_dimension_checks"] = drawings
            if verify_sheet_metal_dxfs:
                preview["planned_sheet_metal_dxf_checks"] = sheet_parts
            return preview
        if not preview["ok"]:
            failures = [row for row in preview["rules"]["findings"] if row["severity"] == "error"]
            raise CadError(CHECKS_NOT_PASSED, "parameter preview failed engineering checks", hint=str(failures))

        if adapter.tracks_native_specs:
            for item in affected:
                if (adapter.current_document(item.file) != item.file or self._work_origin(adapter, item.file, session=session)
                        or item.edited_outside_spec
                        or _sha256(item.file) != item.spec_basis_sha256):
                    raise CadError(CHECKS_NOT_PASSED, f"{item.name} cannot be safely rebuilt from its registered specification",
                                   hint="核对工作区文件和未纳入规格的原生改动后重试")
            graph = self._work_dependencies(adapter, session=session)
            for name in specs:
                native = set(self._refresh_order(models[name].file, graph))
                registered = {item.file for item in self._dependent_models(name, models)}
                if native != registered:
                    raise CadError(CAPABILITY_UNSUPPORTED, f"native and registered dependencies differ for {name}")
        paths = [item.file for item in reversed(affected)]
        adapter.prepare_edit_measurement(paths)
        checkpoint = self._checkpoint(session, "before changing parameters of " + ", ".join(name for name in order if name in specs))
        placeholders = session.placeholders.copy()
        staged = models.copy()
        rebuilt = {}
        verification = {}
        drawing_checks = {}
        flat_dxfs = {}
        try:
            for item in affected:
                result = self._build_model(session, target, staged, specs.get(item.name, item.spec))
                self._check_rebuild(result)
                rebuilt[item.name] = result
            if assemblies or drawings or sheet_parts:
                adapter.prepare_edit_measurement([staged[name].file for name in reversed(order)])
            if assemblies:
                verification = self._verify_project_interference(session, adapter, staged, assemblies)
            if verify_drawing_pdfs or verify_drawing_dimensions:
                drawing_checks = self._verify_project_drawings(session, adapter, staged, drawings,
                                                               verify_pdfs=verify_drawing_pdfs,
                                                               verify_dimensions=verify_drawing_dimensions)
            if drawings:
                for name in order:
                    model = staged[name]
                    if adapter.current_document(model.file) != model.file or _sha256(model.file) != model.spec_basis_sha256:
                        raise CadError(CHECKS_NOT_PASSED, f"{name} changed during batch drawing verification")
            if sheet_parts:
                flat_dxfs = self._verify_project_flat_dxfs(session, adapter, staged, sheet_parts)
            if recalculate_bound:
                write_refresh(refresh)
        except Exception as exc:
            generated = {path for key, path in session.placeholders.items() if placeholders.get(key) != path}
            try:
                self._restore_checkpoint(session, target, checkpoint, [*paths, *sorted(generated)])
                session.placeholders = placeholders
            except Exception as restore_error:
                raise CadError(NATIVE_ERROR, f"{exc}. Checkpoint {checkpoint} restoration failed: {restore_error}") from restore_error
            raise
        self.models[session.id] = staged
        return {"ok": True, "applied": True, "rollback_to": checkpoint, "rebuilt_order": order,
                "rebuilt_dependents": dependents, "models": rebuilt,
                **({"assembly_verification": verification} if require_clear_assemblies else {}),
                **drawing_checks, **({"sheet_metal_dxfs": flat_dxfs} if verify_sheet_metal_dxfs else {}),
                **({"bound_calculations": preview["bound_calculations"]} if recalculate_bound else {})}

    def _verify_project_flat_dxfs(self, session, adapter, models, names):
        with TemporaryDirectory(prefix=".sheet-metal-dxf-", dir=session.out) as folder:
            temporary = Path(folder) / "files"
            temporary.mkdir()
            destination = session.out / Path(folder).name.removeprefix(".")
            receipts = {}
            for name in names:
                model = models[name]
                operation = f"exporting the flat pattern of {name}"
                try:
                    inputs = self._prepare_native_readback(session, adapter, model.file)
                    if inputs.references[model.file]:
                        raise ValueError("registered sheet-metal part has external model references")
                    checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session)
                    if checked[model.file] != model.spec_basis_sha256:
                        raise ValueError("part changed after its registered specifications were built")
                    dxf = temporary / f"{name}.dxf"
                    output = adapter.export(model.file, "dxf", dxf)
                    if output.resolve() != dxf or dxf.is_symlink():
                        raise ValueError("CAD did not produce the requested DXF file")
                    inspected = inspect_flat_dxf(dxf)
                    if inspected["insertion_units"] != 4:
                        raise ValueError("flat-pattern DXF must declare millimeters")
                    self._verify_working_native_inputs(adapter, inputs, operation, session=session)
                    receipts[name] = {"file": str(destination / dxf.name), "sha256": _sha256(dxf),
                                      "source_file": str(model.file), "source_sha256": checked[model.file], **inspected}
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{name} failed flat-pattern DXF verification", hint=str(exc)) from exc
            # Nothing is exposed until all exports have passed. Check earlier inputs again before publishing the set.
            for name, proof in receipts.items():
                model = models[name]
                if (adapter.current_document(model.file) != model.file or _sha256(model.file) != proof["source_sha256"]
                        or _sha256(temporary / Path(proof["file"]).name) != proof["sha256"]):
                    raise CadError(CHECKS_NOT_PASSED, f"{name} or its DXF changed during batch verification")
            temporary.rename(destination)
            for name, proof in receipts.items():
                models[name].extra["sheet_metal_dxf"] = proof
            return receipts

    def _verify_project_interference(self, session: ChangeSession, adapter: CadAdapter, models: dict[str, Model],
                                     assemblies: list[str]) -> dict[str, Any]:
        by_file = {model.file: model for model in models.values()}
        dependencies = self._registered_native_references(session, models)
        placeholder_keys = {adapter.document_key(path) for path in session.placeholders.values()}
        proofs = {}
        for name in assemblies:
            path = models[name].file
            required = self._reference_closure(path, dependencies)
            if any(by_file[file].extra.get("placeholder_instances") for file in (required | {path}) & by_file.keys()):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name} has registered placeholder components",
                               hint="提供真实的标准件或外购件模型后重试")
            proof = self._interference_existing(session, adapter, path, required=required)
            if proof["method"] != "exact" or any(adapter.document_key(Path(ref)) in placeholder_keys for ref in proof["references"]):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name} contains placeholder components in its interference measurement",
                               hint="提供真实的标准件或外购件模型后重试")
            hits = measured_interferences(name, proof)
            if hits:
                raise CadError(CHECKS_NOT_PASSED, f"{name} has native interference after the parameter change",
                               hint=str(list(hits.values())), details={"assembly_verification": proof})
            proofs[name] = proof
        return proofs

    def _verify_project_drawings(self, session: ChangeSession, adapter: CadAdapter, models: dict[str, Model],
                                 names: list[str], *, verify_pdfs: bool, verify_dimensions: bool,
                                 capture_revision_content: bool = False) -> dict[str, Any]:
        registered = self._registered_native_references(session, models)
        pdfs, inspections, dimensions = {}, {}, {}
        for name in names:
            model = models[name]
            drawing = model.file
            inputs = self._prepare_native_readback(session, adapter, drawing)
            owners = {drawing} | self._reference_closure(drawing, inputs.references)
            required = {drawing} | self._reference_closure(drawing, registered)
            if (not required <= owners or inputs.references[drawing] != registered[drawing]
                    or any(not registered[owner] <= inputs.references.get(owner, set()) for owner in required)):
                raise CadError(CHECKS_NOT_PASSED, f"{name} drawing references differ from its registered native models")
            if verify_pdfs:
                pdfs[name], inspections[name] = self._verify_project_drawing_pdf(
                    session, adapter, model, inputs, owners, models=models)
            if verify_dimensions:
                dimensions[name] = self._verify_working_drawing_lengths(session, adapter, model, inputs, require_bindings=True,
                                                                         capture_revision_content=capture_revision_content)
        return {**({"drawing_pdfs": pdfs, "drawing_pdf_inspection": inspections} if verify_pdfs else {}),
                **({"drawing_dimension_verifications": dimensions} if verify_dimensions else {})}

    def _verify_project_drawing_pdf(self, session: ChangeSession, adapter: CadAdapter, model: Model,
                                    inputs: WorkingNativeInputs, owners: set[Path], *, destination: Path | None = None,
                                    review_content: bool = False, review=None, models=None
                                    ) -> tuple[str, dict[str, Any]]:
        name, drawing = model.name, model.file
        views = drawing_print_views(model.resolved, check_broken_tube=adapter.cad == "solidworks")
        pdf = destination if destination is not None else drawing.parent / f"{name}.pdf"
        cuts = [(s, next(v.scale for v in model.resolved.views if v.type == s.parent))
                for s in model.resolved.sections
                if s.view == "side_section" or (adapter.cad == "solidworks" and (s.counterbore_column or s.pointed_slot_cut))]
        slots = ()
        if adapter.cad == "solidworks":
            slots = self._slot_targets(model.resolved, self.models[session.id] if models is None else models)
        printing = self._export_work_pdf(adapter, drawing, pdf, (), inputs, sheet_size=model.resolved.sheet_size,
                                         views=views, session=session, review_content=review_content, side_cuts=cuts,
                                         drawing_plan=model.resolved, review=review, expected_slots=slots)
        return str(pdf), self._drawing_pdf_evidence(session, drawing, pdf, inputs, owners, printing)

    @staticmethod
    def _drawing_pdf_evidence(session: ChangeSession, drawing: Path, pdf: Path, inputs: WorkingNativeInputs,
                              owners: set[Path], printing: dict) -> dict:
        expected = {str(owner): sorted(map(str, inputs.references[owner])) for owner in owners if owner in inputs.references}
        suppressed = printing.get("suppressed_native_references", {})
        if suppressed:
            active = {}
            pending = [str(drawing)]
            while pending:
                owner = pending.pop()
                if owner in active or owner not in expected:
                    continue
                declared = set(expected[owner])
                omitted = set(suppressed.get(owner, ()))
                if omitted and (owner == str(drawing) or not omitted <= declared):
                    raise CadError(CHECKS_NOT_PASSED, f"{drawing.name} PDF export reported invalid suppressed references")
                active[owner] = sorted(declared - omitted)
                pending.extend(active[owner])
            if not suppressed.keys() <= active.keys():
                raise CadError(CHECKS_NOT_PASSED, f"{drawing.name} PDF export reported suppressed references for an unloaded document")
            expected = active
        if printing["loaded_native_references"] != expected:
            raise CadError(CHECKS_NOT_PASSED, f"{drawing.name} PDF export did not load its complete saved reference graph")
        return {**printing, "drawing_file": str(drawing), "sha256": _sha256(pdf),
                "native_sha256": {str(session.work / path): digest for path, digest in inputs.native_sha256.items()},
                "external_native_sha256": {str(path): digest for path, digest in inputs.external.digests.items()}}

    @staticmethod
    def _parameter_preview(models, affected, check_level, *, roots: Collection[str] | None = None):
        proposed = {}
        findings = []
        for item in affected:
            model = models[item.name]
            resolved = model.resolved
            row = {"kind": model.kind, "rules": rules.summarize(model.findings)}
            if model.kind == "assembly":
                if "planned_insert_sites" in model.measured:
                    row["planned_insert_sites"] = model.measured["planned_insert_sites"]
                if model.spec.mounting_sites or model.spec.insert_sites:
                    row["requires_native_site_verification"] = True
            if model.kind == "drawing":
                row["plan"] = {"sheet": resolved.sheet, "scale": resolved.scale, "views": [view.type for view in resolved.views],
                               "dimensions": [{"ref": dim.ref, "view": dim.view, "text": dim.text, "value": dim.value}
                                              for dim in resolved.dims]}
            else:
                row["summary"] = resolved.summary()
            proposed[item.name] = row
            findings.extend({**finding, "model": model.name} for finding in model.findings)
        checks = rules.summarize(findings)
        scope = ({"name": affected[0].name, "kind": affected[0].kind,
                  "planned_dependents": [item.name for item in affected[1:]]} if roots is None else
                 {"planned_order": list(proposed), "planned_dependents": [name for name in proposed if name not in roots]})
        return {"ok": checks["passed"], "applied": False, "dry_run": True, "check_level": check_level,
                **scope, "planned_models": proposed, "rules": checks}

    def _revise_registered_model(self, s, t, master, spec, *, dry_run, updates):
        result = self._revise_registered_parameters(s, t, {master.name: master}, {master.name: spec}, dry_run=dry_run, updates=updates)
        if dry_run:
            result.pop("planned_order")
            commands = result["native_edits"]
            result["native_edits"] = commands.get(master.name, [])
            if dependent_edits := {name: edits for name, edits in commands.items() if name != master.name and edits}:
                result["dependent_native_edits"] = dependent_edits
            return {**result, "name": master.name, "kind": master.kind}
        if not result["applied"]:
            return {**result, "name": master.name, "file": str(master.file)}
        model = result.pop("models")[master.name]
        result.pop("rebuilt_order")
        return {**model, **result}

    def _revise_registered_parameters(self, s, t, masters, specs, *, dry_run, updates, require_clear_assemblies=False):
        adapter, models = t.adapter, self.models[s.id]
        if (not adapter.tracks_native_specs or not adapter.delivers_drawing_pdf
                or adapter.capabilities().get("drawing.native_layout", "none") == "none"):
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify a native parameter revision")
        plate_parameters = {name: plate_thickness_parameter(master.spec, master.resolved, updates[name])
                            for name, master in masters.items() if master.kind == "part" and master.resolved.base_type != "shaft"}
        assembly_parameters = {}
        for name, master in masters.items():
            if master.kind != "assembly":
                continue
            parameters = {key: value for key, value in updates[name].items() if value != master.spec.parameters[key]}
            if any(type(value) not in (int, float) or not math.isfinite(value) for value in parameters.values()):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name} native assembly updates require finite numeric parameter values")
            if parameters:
                assembly_parameters[name] = parameters
        if plate_parameters and adapter.capabilities().get("revise_plate_holes", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native plate thickness")
        models = {**models, **masters}
        dependents = []
        for item in self._affected_models(set(masters), models):
            if item.name in masters:
                continue
            if item.kind == "drawing" and (latest := adapter.current_document(item.file)) is not None and latest != item.file:
                if adapter.document_key(latest) != adapter.document_key(item.file):
                    raise CadError(CHECKS_NOT_PASSED, f"{item.name} resolved to a different native drawing")
                item = replace(item, file=latest)
            dependents.append(item)
        models = {**models, **{item.name: item for item in dependents}}
        affected = self._affected_models(set(masters), models)
        paths = [item.file for item in reversed(affected)]
        for item in affected:
            item.require_current()
            if (adapter.current_document(item.file) != item.file or self._work_origin(adapter, item.file, session=s)
                    or item.edited_outside_spec or item.kind != "drawing" and _sha256(item.file) != item.spec_basis_sha256):
                raise CadError(CHECKS_NOT_PASSED, f"{item.name} must be a current generated workspace document")
        graph = self._work_dependencies(adapter, session=s)
        for name, master in masters.items():
            if set(self._refresh_order(master.file, graph)) != {item.file for item in self._dependent_models(name, models)}:
                raise CadError(CAPABILITY_UNSUPPORTED, f"native and registered dependencies differ for the revision of {name}")

        proposed = models.copy()
        for item in affected:
            draft = BuildResult(item.file, {"status": "planned", "errors": [], "warnings": []}, extra=item.extra)
            self._build_model(s, t, proposed, specs.get(item.name, item.spec), restored=draft)

        adapter.prepare_edit_measurement(paths)
        native_edits, plate_baselines, part_datums = {}, {}, {}
        for name, master in masters.items():
            if master.kind == "assembly":
                continue
            desired = proposed[name].resolved
            try:
                datum_changes = plan_part_datums(master.spec, master.resolved, desired)
            except ValueError as exc:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name}: {exc}") from exc
            if datum_changes:
                part_datums[master.file] = adapter.check_part_datums(master.file, datum_changes)
            if name in plate_parameters:
                original = adapter.read_cold_native(master.file, set())
                self._check_thickness_references(master, original, set(), exact=True)
                controls, command = self._native_plate_thickness_control(adapter, master, desired, plate_parameters[name], original)
                plate_baselines[name] = (original, controls)
                native_edits[name] = [command.model_dump()] if desired.thickness != master.resolved.thickness else []
            else:
                native_edits[name] = self._native_shaft_edits(adapter, master, desired)
        changed_parts = {name: commands for name, commands in native_edits.items() if commands}
        for name, master in masters.items():
            if datums := part_datums.get(master.file):
                native_edits[name] = [*native_edits[name], *({"op": "update_part_datum", "datum": datum.name,
                                                             "frame": datum.frame, **datum.evidence()} for datum in datums)]
        revised = self._affected_models(changed_parts.keys() | assembly_parameters.keys(), models)
        revised_names = {item.name for item in revised}
        revised_dependents = [item for item in dependents if item.name in revised_names]
        changed_specs = {name: spec for name, spec in specs.items() if spec != masters[name].spec}
        assemblies = [item.name for item in revised if item.kind == "assembly"]
        if assemblies and (not adapter.verifies_native_edit_interference or adapter.capabilities().get("interference.exact", "none") == "none"):
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot measure interference for the native revision")
        assembly_baselines, placement_edits = {}, {}
        for item in revised:
            if item.kind != "assembly":
                continue
            inputs = self._prepare_native_readback(s, adapter, item.file)
            references = inputs.references[item.file]
            native = adapter.read_assembly_revision(item.file, references)
            self._check_thickness_references(item, native, references, exact=True)
            registered = {f"{'asm' if models[name].kind == 'assembly' else 'part'}:{name}":
                          Path(adapter.document_key(models[name].file)[1]).stem for name in item.deps}
            try:
                occurrences = adapter.assembly_occurrences(native)
                matched = match_assembly_occurrences(item.resolved, occurrences, registered)
                state = native["assembly_state"]
                constraints = (state["features"], state["constraints"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{item.name} could not verify its original native placements", hint=str(exc)) from exc
            assembly_baselines[item.name] = (occurrences, matched, constraints, inputs, item.file.relative_to(s.work).as_posix())
            try:
                moves, possible_followers, datums = plan_assembly_moves(item.spec, item.resolved, proposed[item.name].resolved, matched)
            except ValueError as exc:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{item.name}: {exc}") from exc
            parameters = assembly_parameters.get(item.name, {})
            if moves or parameters:
                controls = adapter.check_assembly_moves(item.file, native, moves, possible_followers, datums, parameters)
                placement_edits[item.file] = (moves, controls, parameters)
                native_edits[item.name] = [{"op": "set_variable", "name": key, "value": value} for key, value in parameters.items()]
                for instance, native_id in matched.items():
                    if native_id not in moves:
                        continue
                    if datum := controls.datums.get(native_id):
                        command = {"op": "update_placement_datum", "datum": datum.name, "datum_frame": datum.frame, **datum.evidence()}
                    elif native_id in controls.followers:
                        command = {"op": "follow_occurrence", "target_native_id": controls.followers[native_id]}
                    else:
                        command = {"op": "move_occurrence"}
                    native_edits[item.name].append({**command, "native_id": native_id, "instance": instance, "transform": moves[native_id]})
            self._verify_working_native_inputs(adapter, inputs, f"checking the original placements in {item.name}", session=s)
        if changed_parts or placement_edits:
            primary_name, *other = changed_parts or [item.name for item in revised if item.name in assembly_parameters]
            edits = changed_parts.get(primary_name, [])
            primary = masters[primary_name].file
            additional = {masters[name].file: changed_parts[name] for name in other if name in changed_parts}
            check = self.edit_existing(str(primary), edits, dry_run=True, _additional_part_edits=additional)
            if not check["ok"]:
                raise CadError(CHECKS_NOT_PASSED, "native controls rejected the change", hint=str(check["findings"]))
        drawings = [item.name for item in revised_dependents if item.kind == "drawing"]
        plate_drawings = {item.name for item in self._affected_models(plate_parameters.keys() & changed_parts.keys(), models)
                          if item.kind == "drawing"}
        plate_prints = {name: self._plan_native_plate_drawing(s, t, models[name], proposed)
                        for name in drawings if name in plate_drawings}
        preview = self._parameter_preview(proposed, affected, "native_baseline", roots=specs.keys())
        if not preview["ok"]:
            raise CadError(CHECKS_NOT_PASSED, "native revision preview failed engineering checks", hint=str(preview["rules"]["findings"]))
        for name in drawings:
            original, planned = models[name].resolved, proposed[name].resolved
            _check_retained_notes(models[name].spec, original, planned)
            if ((original.sheet_size, original.scale, [view.type for view in original.views])
                    != (planned.sheet_size, planned.scale, [view.type for view in planned.views])):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{name} requires a new sheet, scale or view plan")
        baselines = self._verify_project_drawings(s, adapter, models, [name for name in drawings if name not in plate_prints],
                                                  verify_pdfs=False, verify_dimensions=True,
                                                  capture_revision_content=True)["drawing_dimension_verifications"]
        if dry_run:
            return {**preview, "preserved_native": True, "native_edits": native_edits,
                    "planned_pdf_checks": drawings, "planned_dimension_checks": drawings,
                    **({"native_dimension_updates": {name: self._plate_dimension_preview(baseline.snapshot.report, baseline.targets)
                                                      for name, baseline in plate_prints.items()}} if plate_prints else {}),
                    **({"planned_interference_checks": assemblies} if require_clear_assemblies else {})}
        if not changed_parts and not placement_edits and not changed_specs:
            return {"ok": True, "applied": False, "preserved_native": True, "rules": preview["rules"],
                    "rebuilt_order": [], "rebuilt_dependents": [], "models": {}}

        checkpoint = len(s.checkpoints)
        draft_weights = {models[name].file: proposed[name].resolved.title_block["mass"] for name in drawings}
        master_files = {name: master.file for name, master in masters.items()}
        try:
            root_regens = {}
            if changed_parts or placement_edits:
                for name, path in master_files.items():
                    if path in part_datums and _sha256(path) != masters[name].spec_basis_sha256:
                        raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed after original part datum verification")
                for name, (_, _, _, inputs, _) in assembly_baselines.items():
                    self._verify_working_native_inputs(adapter, inputs, f"starting the native edit for {name}", session=s)
                for name, baseline in plate_prints.items():
                    self._verify_working_native_inputs(adapter, baseline.inputs, f"starting the native edit for {name}", session=s)
                result = self.edit_existing(str(primary), edits, _drawing_weights=draft_weights, _additional_part_edits=additional,
                                            _assembly_edits=placement_edits, _part_datum_edits=part_datums)
                if not result["ok"] or not result.get("applied") or not result["rules"]["passed"]:
                    scope = "models" if placement_edits else ("parts" if plate_parameters else "shafts")
                    raise CadError(CHECKS_NOT_PASSED, f"could not refresh the native {scope} and their dependents",
                                   hint=str(result.get("regen", {}).get("errors") or result.get("findings")))
                root_regens = {primary: result["regen"], **{s.work / rel: row["regen"]
                               for rel, row in result.get("additional_part_edits", {}).items()}}
            else:
                self._checkpoint(s, "before updating native model specifications")
                result = {"refreshed": []}
            current = self.models[s.id]
            verified, verified_plate_drawings = {}, {}
            assembly_placements, part_datum_verifications = {}, {}
            refreshed = {row["file"]: row for row in result["refreshed"]}
            drawing_pdfs, drawing_prints = {}, {}
            rebuilt = current.copy()
            checked_models = {}
            for item in affected:
                if item.name not in revised_names and item.name not in changed_specs:
                    continue
                document = current[item.name] if item.name in revised_names else masters[item.name]
                direct = {current[dep].file for dep in item.deps}
                inputs = self._prepare_native_readback(s, adapter, document.file)
                references = inputs.references.get(document.file, set())
                actual = (adapter.read_assembly_revision(document.file, references) if item.kind == "assembly"
                          else adapter.read_cold_native(document.file, references))
                self._check_thickness_references(document, actual, direct)
                self._verify_working_native_inputs(adapter, inputs, f"checking the revised native document for {item.name}", session=s)
                refreshed_result = refreshed.get(document.file.relative_to(s.work).as_posix())
                regen = refreshed_result or root_regens.get(master_files.get(item.name), item.regen)
                restored = BuildResult(document.file, regen, actual, extra=item.extra)
                checked = self._build_model(s, t, rebuilt, specs.get(item.name, item.spec), restored=restored)
                self._check_rebuild(checked)
                checked_models[item.name] = checked
                if item.name in masters and item.kind == "part":
                    desired = proposed[item.name].resolved
                    if item.name in plate_baselines:
                        original, controls = plate_baselines[item.name]
                        self._verify_saved_plate_thickness(actual, desired, original, controls)
                    elif (adapter.shaft_revision_edits(desired, actual) != [] or
                            not math.isclose(actual.get("volume_mm3", 0), desired.volume_mm3, rel_tol=1e-6, abs_tol=.02)):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} saved shaft differs from the revised specification")
                    if datums := part_datums.get(master_files[item.name]):
                        revised_path = document.file.relative_to(s.work).as_posix()
                        digest = inputs.native_sha256[revised_path]
                        if regen.get("part_datum_sha256") != digest:
                            raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed after its saved datum checks")
                        part_datum_verifications[item.name] = {"file": revised_path, "sha256": digest,
                                                               "datums": [datum.record() for datum in datums]}
                if item.kind == "assembly":
                    if not self._matches_assembly_size(rebuilt[item.name], actual):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} native assembly bounds differ from the revised specification")
                    before, matched, constraints, original_inputs, original_path = assembly_baselines[item.name]
                    revised_path = document.file.relative_to(s.work).as_posix()
                    interference = result.get("assembly_verification", {}).get(revised_path, {})
                    if (interference.get("before", {}).get("sha256") != original_inputs.native_sha256[original_path]
                            or interference.get("after", {}).get("sha256") != inputs.native_sha256[revised_path]):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} native placement and interference evidence used different files")
                    original_file = s.work / original_path
                    if original_file in placement_edits and regen.get("placement_sha256") != inputs.native_sha256[revised_path]:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed after its saved assembly parameter checks")
                    try:
                        state = actual["assembly_state"]
                        if (state["features"], state["constraints"]) != constraints:
                            raise ValueError("native assembly features or constraints changed")
                        after = adapter.assembly_occurrences(actual)
                        placements = verify_assembly_placements(item.resolved, rebuilt[item.name].resolved, before, after, matched)
                        if original_file in placement_edits:
                            _, controls, _ = placement_edits[original_file]
                            for row in placements:
                                if row["native_id"] in controls.followers:
                                    row["target_native_id"] = controls.followers[row["native_id"]]
                                if datum := controls.datums.get(row["native_id"]):
                                    row.update(datum.evidence(), datum_frame=datum.frame)
                    except (KeyError, TypeError, ValueError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} could not verify its revised native placements", hint=str(exc)) from exc
                    assembly_placements[item.name] = {"occurrences": placements, "native_sha256": inputs.native_sha256}
                if item.kind == "drawing":
                    revised_drawing = rebuilt[item.name]
                    if item.name in plate_prints:
                        baseline = plate_prints[item.name]
                        revised_drawing.resolved.title_block = proposed[item.name].resolved.title_block
                        proof, verification = self._verify_project_plate_drawing(s, t, revised_drawing, inputs, baseline)
                        printing = self._verify_revision_pdf(s, adapter, inputs, baseline.layout, proof, regen)
                        verified_plate_drawings[item.name] = {**verification, "pdf_sha256": printing["sha256"]}
                        drawing_prints[item.name] = printing
                        drawing_pdfs[item.name] = printing["file"]
                        revised_drawing.extra = {**revised_drawing.extra, "native_print_layout": proof["layout"]}
                        continue
                    proof = self._verify_working_drawing_lengths(s, adapter, rebuilt[item.name], inputs, require_bindings=True)
                    baseline = baselines[item.name]
                    try:
                        proof["dimensions"] = verify_drawing_length_bindings(
                            proof["planned_lengths"], baseline["dimensions"], proof["dimensions"],
                            original_plan=baseline["planned_lengths"],
                            match_targets=lambda pairs: adapter.match_drawing_length_targets(document.file, direct, pairs))
                    except ValueError as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} lost its original native dimension bindings", hint=str(exc)) from exc
                    try:
                        notes = drawing_note_inventory(actual)
                        verify_drawing_notes(baseline["native_notes"], notes)
                    except (KeyError, TypeError, ValueError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed its original native drawing notes", hint=str(exc)) from exc
                    try:
                        bom = drawing_bom_inventory(actual, rebuilt[item.name].resolved, required="native_bom" in baseline)
                        if bom != baseline.get("native_bom"):
                            raise ValueError("native BOM rows or balloon attachments changed")
                    except (KeyError, TypeError, ValueError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed its original native BOM or balloons", hint=str(exc)) from exc
                    printing = self._verify_revision_pdf(s, adapter, inputs, baseline["layout"], proof, regen)
                    revised_drawing.extra = {**revised_drawing.extra, "native_print_layout": proof["layout"]}
                    drawing_prints[item.name] = printing
                    drawing_pdfs[item.name] = printing["file"]
                    verified[item.name] = {**proof, "preserved_notes": notes, **({"preserved_bom": bom} if bom is not None else {})}
            clear = self._verify_project_interference(s, adapter, rebuilt, assemblies) if require_clear_assemblies else {}
            for name, spec in changed_specs.items():
                _write_spec(s.work / f"{name}.spec.json", spec)
            self.models[s.id] = rebuilt
        except Exception as exc:
            if len(s.checkpoints) > checkpoint:
                try:
                    self._restore_checkpoint(s, t, checkpoint, paths)
                except Exception as restore_error:
                    raise CadError(NATIVE_ERROR, f"{exc}. Native revision checkpoint restoration failed: {restore_error}") from restore_error
            raise
        return {"ok": True, "applied": True, "preserved_native": True, "rules": preview["rules"], "rollback_to": checkpoint,
                "models": checked_models, "rebuilt_order": list(checked_models),
                "rebuilt_dependents": [item.name for item in revised_dependents],
                "drawing_dimension_verifications": verified, "drawing_pdfs": drawing_pdfs, "refreshed": result["refreshed"],
                **({"drawing_verification": verified_plate_drawings} if verified_plate_drawings else {}),
                **({"clear_assembly_verification": clear} if require_clear_assemblies else {}),
                **({"drawing_pdf_inspection": drawing_prints} if drawing_prints else {}),
                **({"part_datum_verifications": part_datum_verifications} if part_datum_verifications else {}),
                **({"assembly_placement_verifications": assembly_placements} if assembly_placements else {}),
                **({"assembly_verification": result["assembly_verification"]} if "assembly_verification" in result else {})}

    def _native_shaft_edits(self, adapter, master, desired) -> list[dict]:
        old = master.resolved
        native = adapter.read_cold_native(master.file, set())
        self._check_thickness_references(master, native, set(), exact=True)
        original_controls = adapter.shaft_revision_edits(old, native)
        edits = adapter.shaft_revision_edits(desired, native)
        if original_controls is None or edits is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"{master.name} does not have a compatible native shaft profile")
        if original_controls:
            raise CadError(CHECKS_NOT_PASSED, f"{master.name} native dimensions differ from its registered specification")
        if not math.isclose(native.get("volume_mm3", 0), old.volume_mm3, rel_tol=1e-6, abs_tol=0.02):
            raise CadError(CHECKS_NOT_PASSED, f"{master.name} native volume differs from its registered shaft")
        controls = {row["name"].casefold(): row for row in adapter.inspect(master.file).get("variables", ())}
        for name, value in desired.parameters.items():
            if value == old.parameters[name]:
                continue
            control = controls.get(name.casefold(), {})
            if type(control.get("value")) not in (int, float) or not math.isclose(control["value"], old.parameters[name], rel_tol=0, abs_tol=1e-4):
                raise CadError(CHECKS_NOT_PASSED, f"{master.name} lost its registered native parameter {name}")
            edits.append({"op": "set_variable", "name": control["name"], "value": value})
        return edits

    @staticmethod
    def _native_plate_thickness_control(adapter, master, desired, parameter, original):
        from ..edit import SetVariable, check_edits

        if any(desired.parameters[key] != value for key, value in master.resolved.parameters.items() if key != parameter):
            raise CadError(CAPABILITY_UNSUPPORTED, "native thickness revision cannot update other derived parameters")
        controls = verify_native_plate(original, master.resolved)
        native = adapter.inspect(master.file)
        variables = [v for v in native.get("variables", ()) if v["name"].casefold() == parameter.casefold()
                     and type(v.get("value")) in (int, float)
                     and math.isclose(v["value"], master.resolved.thickness, rel_tol=0, abs_tol=0.002)]
        if len(variables) != 1:
            raise CadError(CAPABILITY_UNSUPPORTED, "could not identify the original native thickness control")
        command = SetVariable(name=variables[0]["name"], value=desired.thickness)
        if not rules.summarize(check_edits(native, [command]))["passed"]:
            raise CadError(CHECKS_NOT_PASSED, "the native thickness control rejected the requested change")
        return controls, command

    @staticmethod
    def _verify_saved_plate_thickness(saved, desired, original, controls):
        if (verify_native_plate(saved, desired) != controls
                or saved.get("feature_names") != original.get("feature_names")
                or saved.get("plate_cut_ids") != original.get("plate_cut_ids")):
            raise CadError(CHECKS_NOT_PASSED, "the native plate changed feature or hole identity")

    @staticmethod
    def _plate_dimension_preview(report, targets):
        return [{"name": row["name"], "view": row["view"], "old_mm": row["value_mm"], "new_mm": targets[key]}
                for row in report["dimensions"] if (key := native_dimension_key(row)) in targets]

    def _plan_native_plate_drawing(self, session, target, original, proposed) -> PlateResizeDrawingBaseline:
        adapter = target.adapter
        inputs = self._prepare_native_readback(session, adapter, original.file)
        direct = inputs.references[original.file]
        snapshot = adapter.capture_plate_dependent(original.file, resizing=True)
        if snapshot is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"could not verify the original native content of {original.name}")
        self._check_thickness_references(original, snapshot.report, direct, exact=True)
        preserved = {key: value for key, value in snapshot.report.items() if key.startswith("hole_table_") or key == "plate_drawing_views"}
        self._build_model(session, target, proposed, original.spec, restored=BuildResult(original.file, original.regen, preserved, original.extra))
        revised = proposed[original.name].resolved
        if revised.model_kind == "part":
            retain_plate_datum_views(original.resolved, revised)
        plan_thickness_layout(original.resolved, revised, snapshot.report)
        targets = plan_thickness_dimensions(original.resolved, revised, snapshot.report["dimensions"],
                                             snapshot.report["plate_layout"]["roles"], assembly_extents=revised.model_kind == "assembly")
        revised.title_block = {**original.resolved.title_block, "mass": revised.title_block["mass"]}
        layout = self._read_native_revision_layout(adapter, original, direct)
        self._verify_working_native_inputs(adapter, inputs, f"planning the native edit of {original.name}", session=session)
        return PlateResizeDrawingBaseline(snapshot, targets, inputs, layout)

    @staticmethod
    def _read_native_revision_layout(adapter, model, references):
        try:
            layout = adapter.read_published_drawing_layout(model.file, references)
            verify_native_drawing_layout(layout, model.resolved.sheet_size, model.resolved.projection)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} failed native drawing layout verification", hint=str(exc)) from exc
        return layout

    def _verify_project_plate_drawing(self, session, target, revised, inputs, baseline):
        adapter = target.adapter
        direct = inputs.references[revised.file]
        saved = adapter.capture_plate_dependent(revised.file, resizing=True)
        if saved is None or saved.content != baseline.snapshot.content:
            raise CadError(CHECKS_NOT_PASSED, f"{revised.name} changed protected native content")
        before, after = baseline.snapshot.report, saved.report
        self._check_thickness_references(revised, after, direct, exact=True)
        dimensions = verify_resized_dimensions(before["dimensions"], after["dimensions"], baseline.targets)
        if after.get("drawing_weight") != revised.resolved.title_block["mass"]:
            raise CadError(CHECKS_NOT_PASSED, f"{revised.name} did not save the revised drawing weight")
        if (box := before.get("hole_table_box")) is not None:
            retained = after.get("hole_table_box")
            if retained is None or math.dist(box, retained) > 0.02:
                raise CadError(CHECKS_NOT_PASSED, f"{revised.name} moved the native hole table")
        verify_thickness_layout(revised.resolved, before, after)
        preload = tuple(path for path in TopologicalSorter(inputs.references).static_order() if path != revised.file)
        tolerance_baseline = precision_annotations(before) if before.get("tolerance_frames") is not None else None
        tolerance_count = self._verify_saved_tolerance_frames(adapter, revised, preload, tolerance_baseline)
        layout = self._read_native_revision_layout(adapter, revised, direct)
        verified = self._verify_working_native_inputs(adapter, inputs, f"checking the revised drawing of {revised.name}", session=session)
        proof = {"name": revised.name, "layout": layout, "native_sha256": {str(path): digest for path, digest in verified.items()},
                 "external_native_sha256": {str(path): digest for path, digest in inputs.external.digests.items()}}
        original_relative = Path(before["file"]).relative_to(session.work).as_posix()
        verification = {
            "before": {"file": before["file"], "layout": before["plate_layout"], "sha256": baseline.inputs.native_sha256[original_relative]},
            "after": {"file": after["file"], "layout": after["plate_layout"], "sha256": verified[revised.file]},
            "updated_dimensions": dimensions,
            **({"plate_finish_refresh": revised.regen["plate_finish_refresh"]} if "plate_finish_refresh" in revised.regen else {}),
            **({"tolerance_frames_verified_after_save": tolerance_count} if tolerance_count is not None else {}),
        }
        return proof, verification

    def _verify_revision_pdf(self, session, adapter, inputs, original_layout, proof, regen):
        name = proof["name"]
        try:
            regions = revised_native_print_views(original_layout, proof["layout"])
        except ValueError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{name} changed its original native drawing views", hint=str(exc)) from exc
        output, = regen["exports"]
        pdf = Path(output)
        digest = regen["pdf_inspection"]["sha256"]
        if (regen["pdf_native_sha256"] != inputs.native_sha256
                or regen["pdf_external_sha256"] != inputs.external.manifest()["external_native_sha256"]
                or _sha256(pdf) != digest):
            raise CadError(CHECKS_NOT_PASSED, f"{name} saved drawing evidence differs from its exported PDF")
        inspection = self._inspect_pdf(pdf, proof["layout"]["sheet_size_mm"], f"revised PDF for {name}", views=regions)
        self._verify_working_native_inputs(adapter, inputs, f"checking the revised PDF of {name}", session=session)
        if _sha256(pdf) != digest:
            raise CadError(CHECKS_NOT_PASSED, f"{name} PDF changed during print validation")
        regen["pdf_inspection"].update(inspection)
        return {**inspection, "file": output, "sha256": digest, "native_sha256": proof["native_sha256"],
                "external_native_sha256": proof["external_native_sha256"]}

    def _revise_plate_thickness(self, s, t, master, spec, updates, *, dry_run=False):
        adapter = t.adapter
        if (not adapter.tracks_native_specs or not adapter.delivers_drawing_pdf or master.kind != "part"
                or adapter.capabilities().get("revise_plate_holes", "none") == "none"):
            raise CadError(CAPABILITY_UNSUPPORTED, "this target or model does not support native plate thickness revision")
        parameter = plate_thickness_parameter(master.spec, master.resolved, updates)
        part = resolve_part(spec)
        if any(part.parameters[key] != value for key, value in master.resolved.parameters.items() if key != parameter):
            raise CadError(CAPABILITY_UNSUPPORTED, "native thickness revision cannot update other derived parameters")
        findings = rules.check_part(part)
        checks = rules.summarize(findings)
        if not checks["passed"]:
            raise CadError(CHECKS_NOT_PASSED, f"{master.name} failed revised plate checks", hint=str(checks["findings"]))
        if part.thickness == master.resolved.thickness:
            if dry_run:
                return {**self._parameter_preview({master.name: master}, [master], "specification"),
                        "preserved_native": True, "native_dimension_updates": {}}
            return {"ok": True, "name": master.name, "kind": "part", "file": str(master.file),
                    "applied": False, "preserved_native": True, "rules": checks, "rebuilt_dependents": []}
        models = self.models[s.id]
        dependents = self._dependent_models(master.name, models)
        affected = [master, *dependents]
        for item in affected:
            item.require_current()
            if (adapter.current_document(item.file) != item.file or self._work_origin(adapter, item.file)
                    or item.edited_outside_spec
                    or (item.kind != "drawing" and _sha256(item.file) != item.spec_basis_sha256)):
                raise CadError(CHECKS_NOT_PASSED, f"{item.name} must be a current generated workspace document")
        graph = self._work_dependencies(adapter)
        if set(self._refresh_order(master.file, graph)) != {item.file for item in dependents}:
            raise CadError(CAPABILITY_UNSUPPORTED, "native and registered dependencies differ for this thickness revision")
        affected_inputs = self._revised_inputs(master.file, dependents, graph)

        paths = [item.file for item in reversed(affected)]
        next_models = {**models, master.name: replace(master, spec=spec, resolved=part, findings=findings, measured={})}
        snapshots, targets, drawing_source_hashes, baseline_interferences = {}, {}, {}, {}
        if dry_run:
            adapter.prepare_edit_measurement(paths)
        else:
            adapter.unload_generated(paths)
        try:
            original_library = self._baseline_external_inputs(adapter, [item.file for item in dependents], graph)
            original = adapter.read_native(master.file)
            controls, command = self._native_plate_thickness_control(adapter, master, part, parameter, original)
            for item in dependents:
                snapshot = adapter.capture_plate_dependent(item.file, resizing=True)
                if snapshot is None:
                    raise CadError(CAPABILITY_UNSUPPORTED, f"could not verify the original native content of {item.name}")
                self._check_thickness_references(item, snapshot.report, graph[item.file])
                snapshots[item.name] = snapshot
                # Do not feed old measured assembly bounds into the new drawing plan.
                preserved = {k: v for k, v in snapshot.report.items() if k.startswith("hole_table_") or k == "plate_drawing_views"}
                proposed = BuildResult(item.file, item.regen, preserved, item.extra)
                planned = self._build_model(s, t, next_models, item.spec, restored=proposed)
                if not planned["rules"]["passed"]:
                    raise CadError(CHECKS_NOT_PASSED, f"{item.name} failed revised engineering checks",
                                   hint=str(planned["rules"]["findings"]))
                revised = next_models[item.name]
                if item.kind == "assembly":
                    self._check_preserved_plate_plan(item, revised)
                    revised.findings.extend(finding for finding in item.findings if finding["rule"] == "A002")
                    if not self._matches_assembly_size(item, snapshot.report):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} did not match its original assembly bounds")
                    baseline_interferences[item.name] = self._measure_plate_assembly(adapter, item, graph, original_library)
                else:
                    if revised.resolved.model_kind == "part":
                        retain_plate_datum_views(item.resolved, revised.resolved)
                    _check_retained_notes(item.spec, item.resolved, revised.resolved)
                    plan_thickness_layout(item.resolved, revised.resolved, snapshot.report)
                    targets[item.name] = plan_thickness_dimensions(item.resolved, revised.resolved, snapshot.report["dimensions"],
                                                                  snapshot.report["plate_layout"]["roles"])
                    drawing_source_hashes[item.name] = _sha256(item.file)
                    weight = revised.resolved.title_block["mass"]
                    revised.resolved.title_block = {**item.resolved.title_block, "mass": weight}
        finally:
            adapter.unload_generated(paths)

        if dry_run:
            dimensions = {name: self._plate_dimension_preview(snapshots[name].report, values)
                          for name, values in targets.items()}
            return {**self._parameter_preview(next_models, affected, "native_baseline"), "preserved_native": True,
                    "native_dimension_updates": dimensions, "current_assembly_interference": {
                        name: proof for name, (proof, _) in baseline_interferences.items()}}

        checkpoint = self._checkpoint(s, f"before resizing plate {master.name}")
        pdfs, pdf_inspections, drawing_verification, assembly_verification = {}, {}, {}, {}
        try:
            result = adapter.apply_edits(master.file, [command])
            regen = result["regen"]
            if regen["status"] == "errors":
                raise CadError(NATIVE_ERROR, f"{master.name} native thickness regeneration failed: {regen.get('errors')}")
            written = self._written_work_file(adapter, master.file, result)
            adapter.unload_generated([written])
            verified = adapter.read_native(written)
            self._verify_saved_plate_thickness(verified, part, original, controls)
            revised = next_models[master.name]
            revised.file, revised.regen, revised.measured = written, regen, verified
            revised.spec_basis_sha256 = _sha256(written)
            saved = {master.file: written}
            drawing_inputs = {}
            for item in dependents:
                inputs = affected_inputs[item.file] - {item.file}
                preload = [path for owner, path in saved.items() if owner in inputs]
                revised = next_models[item.name]
                options = {}
                if item.kind == "drawing":
                    options = {"defer_pdf": True, "drawing_weight": revised.resolved.title_block["mass"]}
                    if "tolerance_frames" in snapshots[item.name].report:
                        options["expected_annotations"] = precision_annotations(snapshots[item.name].report)
                    drawing_inputs[item.name] = tuple(preload)
                value = adapter.refresh(item.file, preload=preload, **options)
                if value["status"] == "errors" or value.get("dangling"):
                    raise CadError(CHECKS_NOT_PASSED, f"{item.name} could not refresh its original native document", hint=str(value))
                revised.file, revised.regen = self._written_work_file(adapter, item.file, value), value
                saved[item.file] = revised.file

            final_paths = [saved[item.file] for item in reversed(affected)]
            adapter.unload_generated(final_paths)
            if original_library is not None:
                current_library = self._work_external_inputs(adapter, original_library.direct.keys(), graph, saved)
                self._verify_work_external_inputs(original_library, current_library)
            for item in sorted(dependents, key=lambda row: row.kind != "assembly"):
                revised = next_models[item.name]
                original_snapshot = snapshots[item.name]
                actual = adapter.capture_plate_dependent(revised.file, resizing=True)
                if actual is None or actual.content != original_snapshot.content:
                    raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed protected native content")
                expected = {saved.get(Path(ref), Path(ref)).resolve() for ref in original_snapshot.report["references"]}
                self._check_thickness_references(revised, actual.report, expected, exact=True)
                if item.kind == "assembly":
                    if not self._matches_assembly_size(revised, actual.report):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} did not match its revised assembly bounds")
                    assembly_verification[item.name] = self._verify_plate_assembly_interferences(
                        adapter, item, revised.file, baseline_interferences[item.name],
                        {owner: saved[owner] for owner in affected_inputs[item.file] - {item.file}})
                else:
                    baseline, readback = original_snapshot.report, actual.report
                    tolerance_baseline = precision_annotations(baseline) if baseline.get("tolerance_frames") is not None else None
                    tolerance_count = self._verify_saved_tolerance_frames(adapter, revised, drawing_inputs[item.name],
                                                                          tolerance_baseline)
                    dimensions = verify_resized_dimensions(baseline["dimensions"], readback["dimensions"], targets[item.name])
                    if readback.get("drawing_weight") != revised.resolved.title_block["mass"]:
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} did not save the revised drawing weight")
                    if (box := baseline.get("hole_table_box")) is not None:
                        saved_box = readback.get("hole_table_box")
                        if saved_box is None or math.dist(box, saved_box) > 0.02:
                            raise CadError(CHECKS_NOT_PASSED, f"{item.name} moved the native hole table")
                    verify_thickness_layout(revised.resolved, baseline, readback)
                    pdf = revised.file.parent / f"{item.name}.pdf"
                    inputs = self._working_native_inputs(adapter, item.file, graph, saved, drawing_inputs[item.name], original_library)
                    printing = self._export_work_pdf(
                        adapter, revised.file, pdf, drawing_inputs[item.name], inputs, sheet_size=revised.resolved.sheet_size,
                        expected_designer=revised.resolved.title_block.get("designer"),
                        expected_notes=revised.resolved.notes if revised.resolved.parameterized_notes else (),
                        expected_pilots=pilot_note_plan(revised.resolved),
                        expected_slots=self._slot_targets(revised.resolved, next_models))
                    pdf_digest = _sha256(pdf)
                    pdf_inspections[item.name] = {**printing, "sha256": pdf_digest}
                    pdfs[item.name] = str(pdf)
                    drawing_verification[item.name] = {
                        "before": {"file": str(item.file), "layout": baseline["plate_layout"],
                                   "hole_table_box": baseline.get("hole_table_box"), "weight": baseline.get("drawing_weight"),
                                   "sha256": drawing_source_hashes[item.name]},
                        "after": {"file": str(revised.file), "layout": readback["plate_layout"],
                                  "hole_table_box": readback.get("hole_table_box"), "weight": readback.get("drawing_weight"),
                                  "sha256": _sha256(revised.file)},
                        "updated_dimensions": dimensions,
                        "pdf_sha256": pdf_digest,
                        **({"plate_finish_refresh": revised.regen["plate_finish_refresh"]} if "plate_finish_refresh" in revised.regen else {}),
                        **({"tolerance_frames_verified_after_save": tolerance_count} if tolerance_count is not None else {}),
                    }
                revised.measured = actual.report
                revised.spec_basis_sha256 = _sha256(revised.file)
            adapter.unload_generated(final_paths)
            self._retain_working_datum_edits(s, adapter, saved)
            _write_spec(s.work / f"{master.name}.spec.json", spec)
            models.update({item.name: next_models[item.name] for item in affected})
        except Exception as exc:
            try:
                self._restore_checkpoint(s, t, checkpoint, paths)
            except Exception as restore_error:
                raise CadError(NATIVE_ERROR, f"{exc}. Checkpoint {checkpoint} restoration failed: {restore_error}") from restore_error
            raise
        return {"ok": True, "name": master.name, "kind": "part", "file": str(written), "regen": regen, "rules": checks,
                "summary": part.summary(), "measured": verified, "applied": True, "preserved_native": True,
                "rebuilt_dependents": [item.name for item in dependents], "drawing_pdfs": pdfs, "drawing_pdf_inspection": pdf_inspections,
                "drawing_verification": drawing_verification, "assembly_verification": assembly_verification, "rollback_to": checkpoint}

    @staticmethod
    def _verify_saved_tolerance_frames(adapter, model, preload, baseline):
        if baseline is None:
            return None
        digest = _sha256(model.file)
        adapter.unload_generated([model.file])
        frames = adapter.verify_drawing_annotation_references(model.file, preload, baseline)
        if adapter.current_document(model.file) != model.file or _sha256(model.file) != digest:
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} changed during saved tolerance frame readback")
        if frames["dangling"]:
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} changed saved native drawing annotations",
                           hint=str(frames["dangling_details"]))
        return frames["tolerance_frames_checked"]

    @staticmethod
    def _check_thickness_references(model, report, expected, *, exact=False):
        refs = {Path(path).resolve() for path in report.get("references", ())}
        if (report.get("source") != "cad" or report.get("kind") != model.kind
                or Path(report.get("file", "")).resolve() != model.file.resolve()
                or report.get("unresolved_references") or report.get("dangling")
                or expected - refs or (exact and refs != expected)):
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} did not retain verified native references")

    @staticmethod
    def _matches_assembly_size(model, report):
        measured = report.get("bbox_mm", ())
        return len(measured) == 3 and all(math.isclose(actual, target, rel_tol=0, abs_tol=0.1)
                                           for actual, target in zip(measured, model.resolved.bbox.size))

    @staticmethod
    def _reference_closure[T](file: T, dependencies: dict[T, set[T]]) -> set[T]:
        seen, pending = {file}, list(dependencies.get(file, ()))
        while pending:
            child = pending.pop()
            if child not in seen:
                seen.add(child)
                pending.extend(dependencies.get(child, ()))
        return seen - {file}

    @staticmethod
    def _measure_assembly_interferences(adapter, name, file, required, *, exact=False, preload=None):
        digest = _sha256(file)
        measurement = adapter.measure_interference(file) if preload is None else adapter.measure_edit_interference(file, preload)
        volumes = measured_interferences(name, measurement)
        loaded = {Path(path).resolve() for path in measurement.get("references", ())}
        missing = required - loaded
        unexpected = loaded - required if exact else set()
        if (not loaded and (preload is None or volumes)) or Path(measurement.get("file", "")).resolve() != file.resolve() or missing or unexpected:
            raise CadError(CHECKS_NOT_PASSED, f"{name} interference measurement used unexpected native references",
                           hint=f"measured {measurement.get('file')!r}; missing {list(map(str, sorted(missing)))}; "
                                f"unexpected {list(map(str, sorted(unexpected)))}")
        if adapter.current_document(file) != file or _sha256(file) != digest:
            raise CadError(CHECKS_NOT_PASSED, f"{name} changed during the native interference measurement")
        return ({"file": str(file), "sha256": digest, "references": {str(path): _sha256(path) for path in sorted(loaded)},
                 "interferences": list(volumes.values())}, volumes)

    def _measure_existing_assembly(self, adapter, s, file, source_keys, preload):
        proof, volumes = self._measure_assembly_interferences(adapter, file.name, file, set(), preload=preload)
        for raw in proof["references"]:
            ref = Path(raw)
            if ref.is_relative_to(s.work):
                if adapter.current_document(ref) != ref:
                    raise CadError(CHECKS_NOT_PASSED, f"{file.name} measured an earlier working iteration: {ref.name}")
            elif adapter.document_key(ref) in source_keys:
                raise CadError(CHECKS_NOT_PASSED, f"{file.name} measured an original source instead of its workspace copy: {ref}")
        return proof, volumes

    def _measure_plate_assembly(self, adapter, item, dependencies, original_library):
        models = self._reference_closure(item.file, dependencies)
        proof, volumes = self._measure_assembly_interferences(adapter, item.name, item.file, models)
        if original_library is not None:
            self._verify_measured_external_inputs(proof, original_library, models | {item.file})
        return proof, volumes

    def _verify_plate_assembly_interferences(self, adapter, original, revised_file, baseline, replacements):
        before, original_interferences = baseline
        expected = {replacements.get(path, path) for path in map(Path, before["references"])}
        after, revised_interferences = self._measure_assembly_interferences(adapter, original.name, revised_file, expected, exact=True)
        revised_digests = {Path(path): digest for path, digest in after["references"].items()}
        if changed := [path for path, digest in before["references"].items()
                       if Path(path) not in replacements and revised_digests[Path(path)] != digest]:
            raise CadError(CHECKS_NOT_PASSED, f"{original.name} loaded modified references outside the revision",
                           hint=str(changed))
        verify_interferences(original.name, original_interferences, revised_interferences)
        return {"before": before, "after": after}

    def move_plate_holes(self, name: str, moves: list[HoleMove], dry_run: bool = False) -> dict[str, Any]:
        from ..edit import SetVariable, check_edits

        s = self._session()
        t = self._target(s.target_id)
        adapter = t.adapter
        with t.lock:
            if adapter.capabilities().get("revise_plate_holes", "none") == "none":
                raise CadError(CAPABILITY_UNSUPPORTED, "target does not support registered plate hole revision")
            models = self.models[s.id]
            m = self._get(name)
            m.require_current()
            if m.kind != "part":
                raise CadError(SPEC_INVALID, f"{name} is not a part")
            spec, part, changes = move_plate_holes(m.spec, m.resolved, moves)
            holes = [(f"{group}[{i}]", center, diameter) for (group, i), (center, diameter) in plate_holes(part).items()]
            if conflict := rules.rectangular_through_hole_conflict(plate_bounds(part), holes):
                raise CadError(SPEC_INVALID, conflict)
            findings = rules.check_part(part)
            result = {"name": name, "file": str(m.file), "changes": changes, "applied": False}
            part_checks = rules.summarize(findings)
            if not changes or not part_checks["passed"]:
                return {**result, "ok": part_checks["passed"], "rules": part_checks}

            dependents = self._dependent_models(name, models)
            affected = [m, *dependents]
            for item in affected:
                path = item.file
                item.require_current()
                if adapter.current_document(path) != path or self._work_origin(adapter, path):
                    raise CadError(CHECKS_NOT_PASSED, f"{path.name} must be a current generated workspace document")
            keys = {adapter.document_key(item.file) for item in affected}
            if adapter.tracks_native_specs:
                edited_files = [item.file.name for item in affected
                                if item.edited_outside_spec
                                or (item.kind != "drawing" and item.spec_basis_sha256 is not None
                                    and _sha256(item.file) != item.spec_basis_sha256)]
            else:
                edited_files = [edit["file"] for edit in s.edits if adapter.document_key(s.work / edit["file"]) in keys]
            if edited_files:
                raise CadError(CHECKS_NOT_PASSED, f"affected documents contain separately recorded native edits: {edited_files}",
                               hint="先提交包含原生改动的完整规格，再修改孔位")
            dependencies = self._work_dependencies(adapter)
            if unmanaged := [path.name for path in self._refresh_order(m.file, dependencies) if adapter.document_key(path) not in keys]:
                raise CadError(CAPABILITY_UNSUPPORTED, f"dependent documents lack registered specifications: {unmanaged}")
            affected_inputs = self._revised_inputs(m.file, dependents, dependencies)

            before = adapter.read_native(m.file)
            bindings = verify_native_plate(before, m.resolved)
            edits = [SetVariable(name=bindings[change["group"], change["index"]][axis], value=value)
                     for change in changes for axis, value in change["updates"].items()]
            native = adapter.inspect(m.file)
            signed = {v["name"] for v in native.get("variables", []) if v.get("kind") == "signed"}
            if any(edit.name not in signed for edit in edits):
                raise CadError(CAPABILITY_UNSUPPORTED, "the native hole location controls are not editable signed variables")
            planned = [item.name for item in dependents]
            checks = rules.summarize(findings + check_edits(native, edits))
            if dry_run or not checks["passed"]:
                return {**result, "ok": checks["passed"], "rules": checks, "planned_dependents": planned}

            checkpoint = self._checkpoint(s, f"before moving plate holes in {name}")
            drawing_pdfs, pdf_inspections, drawing_verification, assembly_verification = {}, {}, {}, {}
            try:
                adapter.unload_generated([item.file for item in reversed(affected)])
                original_library = self._baseline_external_inputs(adapter, [item.file for item in dependents], dependencies)
                drawings = {item.file: adapter.capture_plate_drawing(item.file, m.file, m.resolved, item.resolved)
                            for item in dependents if item.kind == "drawing" and item.spec.model == name}
                preserved = {item.name: snapshot for item in dependents if item.file not in drawings
                             if (snapshot := adapter.capture_plate_dependent(item.file)) is not None}
                assembly_interferences = {
                    item.name: self._measure_plate_assembly(adapter, item, dependencies, original_library)
                    for item in dependents if item.kind == "assembly" and item.name in preserved
                }
                if preserved:
                    adapter.unload_generated([item.file for item in reversed(affected)])
                edited = adapter.apply_edits(m.file, edits)
                regen = edited["regen"]
                if regen["status"] == "errors":
                    raise CadError(NATIVE_ERROR, f"{name} native regeneration failed: {regen.get('errors')}")
                written = self._written_work_file(adapter, m.file, edited)
                adapter.unload_generated([written])
                measured = adapter.read_native(written)
                if verify_native_plate(measured, part) != bindings:
                    raise CadError(NATIVE_ERROR, f"{name} native hole controls changed identity")
                _write_spec(s.work / f"{name}.spec.json", spec)
                models[name] = replace(m, spec=spec, resolved=part, file=written, regen=regen,
                                       measured=measured, findings=findings,
                                       spec_basis_sha256=_sha256(written) if m.spec_basis_sha256 is not None else None)
                saved_models = {m.file: written}
                drawing_inputs = {}
                # Assemblies cannot depend on drawings. Keep their original dependency order
                # and finish native interference checks ahead of drawing regeneration or export.
                updates = sorted(dependents, key=lambda item: item.kind != "assembly") if assembly_interferences else dependents
                for item in updates:
                    upstream = affected_inputs[item.file] - {item.file}
                    preload = [path for owner, path in saved_models.items() if owner in upstream]
                    if item.kind == "drawing":
                        drawing_inputs[item.name] = tuple(preload)
                    if snapshot := preserved.get(item.name):
                        options = {"defer_pdf": True} if item.kind == "drawing" and adapter.delivers_drawing_pdf else {}
                        if item.kind == "drawing" and "tolerance_frames" in snapshot.report:
                            options["expected_annotations"] = precision_annotations(snapshot.report)
                        regenerated = adapter.refresh(item.file, preload=preload, **options)
                        if regenerated["status"] == "errors" or regenerated.get("dangling"):
                            raise CadError(CHECKS_NOT_PASSED, f"{item.name} could not regenerate the original document: {regenerated}")
                        current = self._written_work_file(adapter, item.file, regenerated)
                        saved = BuildResult(current, regenerated, snapshot.report, item.extra)
                        build_result = self._build_model(s, t, models, item.spec, restored=saved)
                        if item.kind == "drawing":
                            _check_retained_notes(item.spec, item.resolved, models[item.name].resolved)
                        self._check_preserved_plate_plan(item, models[item.name])
                        if item.kind == "assembly":
                            models[item.name].findings.extend(f for f in item.findings if f["rule"] == "A002")
                    else:
                        plate_drawing = item.file if item.file in drawings else None
                        build_result = self._build_model(s, t, models, item.spec, plate_drawing=plate_drawing,
                                                         plate_baseline=drawings.get(plate_drawing))
                    if build_result["regen"]["status"] == "errors" or not build_result["rules"]["passed"]:
                        detail = build_result["regen"].get("errors") or build_result["rules"]["findings"]
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} failed reissue: {detail}")
                    current = models[item.name].file
                    saved_models[item.file] = current
                    if item.kind == "assembly":
                        if item.name in assembly_interferences:
                            adapter.unload_generated([current])
                            assembly_verification[item.name] = self._verify_plate_assembly_interferences(
                                adapter, item, current, assembly_interferences[item.name], {owner: saved_models[owner] for owner in upstream})
                saved_files = [models[item.name].file for item in reversed(affected)]
                if dependents:
                    adapter.unload_generated(saved_files)
                if original_library is not None:
                    current_library = self._work_external_inputs(adapter, original_library.direct.keys(), dependencies, saved_models)
                    self._verify_work_external_inputs(original_library, current_library)
                for item in dependents:
                    rebuilt = models[item.name]
                    baseline = preserved.get(item.name)
                    if baseline is not None:
                        saved = adapter.capture_plate_dependent(rebuilt.file)
                        if saved is None or saved.content != baseline.content:
                            raise CadError(CHECKS_NOT_PASSED, f"{item.name} changed protected native assembly or drawing content")
                        report = saved.report
                    else:
                        report = adapter.read_native(rebuilt.file)
                    refs = {Path(ref).resolve() for ref in report.get("references", ())}
                    expected = {models[ref].file.resolve() for ref in rebuilt.deps}
                    if baseline is not None:
                        expected = {saved_models.get(Path(ref), Path(ref)).resolve() for ref in baseline.report["references"]} | expected
                    if (report.get("source") != "cad" or report.get("kind") != rebuilt.kind
                            or report.get("unresolved_references") or report.get("dangling") or expected - refs
                            or (baseline is not None and refs != expected)):
                        raise CadError(CHECKS_NOT_PASSED, f"{item.name} failed native reference or annotation readback")
                    rebuilt.measured = report
                    for view, values in rebuilt.extra.get("native_ordinate_values", {}).items():
                        actual = sorted(d["value_mm"] for d in report.get("dimensions", ()) if d.get("kind") == "ordinate"
                                        and d.get("view") == view and d.get("associative") and d.get("nominal"))
                        if len(actual) != len(values) or any(abs(a - b) > 0.02 for a, b in zip(actual, sorted(values))):
                            raise CadError(CHECKS_NOT_PASSED, f"{item.name} did not save the planned ordinate dimensions in {view}")
                    if rebuilt.kind == "drawing":
                        plate_baseline = drawings.get(item.file)
                        if baseline is not None:
                            tolerances = (precision_annotations(baseline.report)
                                          if baseline.report.get("tolerance_frames") is not None else None)
                        else:
                            tolerances = plate_baseline.tolerance_frames if plate_baseline is not None else None
                        count = self._verify_saved_tolerance_frames(adapter, rebuilt, drawing_inputs[item.name], tolerances)
                        if count is not None:
                            drawing_verification[item.name] = {"file": str(rebuilt.file), "sha256": _sha256(rebuilt.file),
                                                               "tolerance_frames_verified_after_save": count}
                        preview = rebuilt.file.parent / f"{item.name}.pdf"
                        if adapter.delivers_drawing_pdf:
                            preload = drawing_inputs[item.name]
                            inputs = self._working_native_inputs(adapter, item.file, dependencies, saved_models, preload, original_library)
                            evidence = self._export_work_pdf(adapter, rebuilt.file, preview, preload, inputs,
                                                             sheet_size=rebuilt.resolved.sheet_size,
                                                             expected_designer=rebuilt.resolved.title_block.get("designer"),
                                                             expected_notes=rebuilt.resolved.notes if rebuilt.resolved.parameterized_notes else (),
                                                             expected_pilots=pilot_note_plan(rebuilt.resolved),
                                                             expected_slots=self._slot_targets(rebuilt.resolved, models))
                            pdf_inspections[item.name] = {**evidence, "sha256": _sha256(preview)}
                            drawing_pdfs[item.name] = str(preview)
                        elif baseline is not None and preview.is_file() and str(preview) not in rebuilt.regen.get("exports", ()):
                            adapter.export(rebuilt.file, "pdf", preview)
                adapter.unload_generated(saved_files)
                self._retain_working_datum_edits(s, adapter, saved_models)
                s.log("move_plate_holes", {"name": name, "changes": changes}, {"rebuilt": planned, "checkpoint": checkpoint})
            except Exception as exc:
                try:
                    self._restore_checkpoint(s, t, checkpoint, [item.file for item in reversed(affected)])
                except Exception as restore_error:
                    raise CadError(NATIVE_ERROR, f"{exc}; checkpoint {checkpoint} restoration failed: {restore_error}") from restore_error
                raise

            return {**result, "ok": True, "applied": True, "file": str(written), "regen": regen, "rules": checks,
                    "rebuilt_dependents": planned, "rollback_to": checkpoint,
                    **({"drawing_pdfs": drawing_pdfs, "drawing_pdf_inspection": pdf_inspections} if drawing_pdfs else {}),
                    **({"drawing_verification": drawing_verification} if drawing_verification else {}),
                    **({"assembly_verification": assembly_verification} if assembly_verification else {})}

    @staticmethod
    def _check_preserved_plate_plan(original: Model, current: Model) -> None:
        old, new = original.resolved, current.resolved
        if current.kind == "assembly":
            def placements(assembly):
                return [(inst.id, inst.source.source, inst.transform) for inst in assembly.instances]

            compatible = placements(old) == placements(new)
        else:
            def requirements(plan):
                return (plan.sheet, plan.sheet_size, plan.scale, plan.projection, [(view.type, view.scale) for view in plan.views],
                        [(dim.view, dim.kind, dim.axis, dim.ref, dim.value, dim.text, dim.at) for dim in plan.dims],
                        [(row["item"], row["part_no"], row["qty"]) for row in plan.bom],
                        [(balloon["item"], balloon["instance"]) for balloon in plan.balloons], plan.asm_section)

            compatible = requirements(old) == requirements(new)
        if not compatible:
            raise CadError(CAPABILITY_UNSUPPORTED, f"{current.name} requires a new assembly or drawing plan for this hole revision")

    # ---------------- checks / outputs ----------------
    @staticmethod
    def _unregistered_work_drawings(s: ChangeSession, adapter: CadAdapter,
                                    registered: set[tuple[Path, str]]) -> dict[tuple[Path, str], Path]:
        native_files = {s.work / relative for relative in s.source_paths}
        native_files.update(s.work / row["file"] for row in s.restored_native_models.values())
        native_files.update(s.work / relative for relative in s.restored_native_pdfs)
        native_files.update(s.work / row["file"] for edit in s.edits for row in [edit, *edit["refreshed"]])
        drawings = {}
        for path in sorted(native_files):
            key = adapter.document_key(path)
            if Path(key[1]).suffix == adapter.ext["drawing"].casefold() and key not in registered and key not in drawings:
                drawings[key] = adapter.current_document(path) or path
        return drawings

    def _missing_part_drawings(self) -> list[dict[str, str]]:
        return self._missing_work_drawings(set())[0]

    def _missing_work_drawings(self, assembly_names: set[str]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        models = self._models()
        s = self._session()
        registered = [m for m in models.values() if m.kind == "drawing"]
        covered = {name for drawing in registered if drawing.file.is_file() for name in drawing.deps}
        expected = {m.name: {"name": m.name, "part_no": m.spec.part_no, "file": str(m.file)}
                    for m in models.values() if m.name in assembly_names
                    or (m.kind == "part" and m.spec.category not in {"purchased", "standard"})}
        t = self._target(s.target_id)
        adapter = t.adapter
        with t.lock:
            native = self._continued_native_models(s, adapter)
            expected.update({name: {"name": name, "file": str(s.work / row["file"])}
                             for name, row in native.items() if row["kind"] == "part"})
            if expected.keys() - covered:
                drawings = self._unregistered_work_drawings(s, adapter, {adapter.document_key(m.file) for m in registered})
                # Some CAD formats use the same extension for assemblies and drawings.
                if adapter.ext["drawing"].casefold() in {adapter.ext[kind].casefold() for kind in ("part", "assembly")}:
                    confirmed = set(self._native_pdf_receipts(s, adapter))
                    confirmed.update(adapter.document_key(s.work / row["file"])
                                     for row in native.values() if row["kind"] == "drawing")
                    drawings = {key: path for key, path in drawings.items() if key in confirmed}
                existing = [path for path in drawings.values() if path.is_file()]
                if existing:
                    dependencies = self._work_dependencies(adapter, session=s, direct_roots=existing)
                    drawn = {adapter.document_key(path) for refs in dependencies.values() for path in refs}
                    covered.update(name for name, row in expected.items() if adapter.document_key(Path(row["file"])) in drawn)
        missing_parts, missing_assemblies = [], []
        for name in sorted(expected.keys() - covered):
            missing = missing_assemblies if name in assembly_names else missing_parts
            missing.append(expected[name])
        return missing_parts, missing_assemblies

    def _gates(self, *, missing_part_drawings: list[dict[str, str]] | None = None, delivery=None) -> dict[str, bool]:
        ms = list(self._models().values())
        s = self._session()
        s_edits = s.edits
        if missing_part_drawings is None:
            missing_part_drawings = self._missing_part_drawings()
        if delivery is None:
            delivery = drawing_delivery(s, self._models())
        part_gaps = delivery and delivery["pending_part_sources"]
        pending_sources = any(m.kind in ("part", "assembly") and source_status(m.spec.properties) for m in ms)
        return {
            "has_models": bool(ms or s_edits or s.restored_native_models),
            "edits_ok": all(e["regen"]["status"] != "errors" and rules.summarize(e["findings"])["passed"]
                            for e in s_edits),
            "regen_ok": all(m.regen["status"] != "errors" and not m.needs_rebuild for m in ms),
            "rules_no_error": all(rules.summarize(m.findings)["passed"] for m in ms if m.kind != "drawing"),
            "drawings_no_error": all(rules.summarize(m.findings)["passed"] for m in ms if m.kind == "drawing"),
            "every_part_has_drawing": not missing_part_drawings and not part_gaps,
            **({"source_reviews_clear": not pending_sources}
               if pending_sources or "source_reviews_clear" in s.policy.commit_requires else {}),
            **({"drawing_delivery": delivery["passed"]} if delivery else {}),
            release_gates.GATE: release_gates.passed(
                release_gates.interference_state(self, s, self._target(s.target_id).adapter)),
        }

    def validate(self, name: str | None = None) -> dict[str, Any]:
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            if self._session() is not session:
                raise CadError(NO_CHANGE_SESSION, "the current change session switched before validation")
            result = self._validation_snapshot(name)
            if coverage := self._project_mounting_checks(session, target.adapter):
                result["mounting_coverage"] = coverage
                result["gates"]["mounting_coverage"] = all(row["passed"] for row in coverage.values())
            return result

    def _validation_snapshot(self, name=None):
        ms = [self._get(name)] if name else list(self._models().values())
        missing = self._missing_part_drawings()
        delivery = drawing_delivery(self._session(), self._models())
        return {"ok": True, "gates": self._gates(missing_part_drawings=missing, delivery=delivery),
                "missing_part_drawings": missing, **({"drawing_delivery": delivery} if delivery else {}),
                **({"source_review": review} if (review := source_summary(self._models())) else {}),
                "models": [{**m.brief(), "findings": m.findings} for m in ms]}

    def verify_drawing(self, name: str) -> dict[str, Any]:
        session = self._session()
        target = self._target(session.target_id)
        adapter = target.adapter
        with target.lock:
            model = self._get(name, session=session)
            if model.kind != "drawing":
                raise CadError(SPEC_INVALID, f"{name} is not a registered drawing")
            model.require_current()
            if adapter.capabilities().get("drawing.native_layout", "none") == "none":
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify saved native drawing dimensions and layout")
            inputs = self._registered_drawing_inputs(session, adapter, model, self.models[session.id])
            return self._verify_working_drawing_lengths(session, adapter, model, inputs, review_annotations=True)

    def _registered_drawing_inputs(self, session: ChangeSession, adapter: CadAdapter, drawing: Model,
                                   models: dict[str, Model]) -> WorkingNativeInputs:
        path = drawing.file
        registered = self._registered_native_references(session, models)
        inputs = self._prepare_native_readback(session, adapter, path)
        owners = {path} | self._reference_closure(path, registered)
        if (inputs.references[path] != registered[path]
                or any(not registered[owner] <= inputs.references.get(owner, set()) for owner in owners)):
            raise CadError(CHECKS_NOT_PASSED, f"{drawing.name} does not reference the registered native models")
        # Closing documents for readback can change their bytes without changing
        # any saved reference paths. Bind the exact snapshot used for the reprint.
        self._require_review_model_inputs(adapter, drawing.name, models, {k: m.deps for k, m in models.items()},
                                          captured=inputs.workspace_digests(session.work))
        return inputs

    def prepare_review(self, *, compare_to: str | None = None, assemblies: list[str] | None = None,
                       change_note: str | None = None,
                       _before_document=None, _project_review=None, _before_cached_document=None) -> dict[str, Any]:
        from ..design_review import design_review
        from ..drawing_review import edit_review_evidence, pending_native_drawings, render_sheet_previews, review_html
        from ..learn.review import stage_manufacturing_reviews
        from ..review_comparison import compare_assembly_interferences, compare_reviews, stage_review_baseline

        session = self._session()
        target = self._target(session.target_id)
        adapter = target.adapter
        with target.lock, TemporaryDirectory(prefix=".review-", dir=session.out) as folder:
            if self._session() is not session:
                raise CadError(NO_CHANGE_SESSION, "the current change session switched before preparing review")
            stage = Path(folder)
            baseline = None
            if compare_to is not None:
                try:
                    baseline, baseline_sha256 = stage_review_baseline(session.out, compare_to, stage, project=session.project,
                                                                      change_id=session.id, target=target.id)
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    raise CadError(SPEC_INVALID, "cannot use the selected review baseline", hint=str(exc)) from exc
            models = self.models[session.id]
            drawings = sorted((m for m in models.values() if m.kind == "drawing"), key=lambda m: m.name)
            assembly_models = {m.name: m for m in models.values() if m.kind == "assembly"}
            registered_assemblies = {adapter.document_key(m.file): m for m in assembly_models.values()}
            drawn_models = {drawing.spec.model for drawing in drawings if drawing.file.is_file()}
            if assemblies is None:
                assembly_paths = self._edited_assembly_paths(session, adapter)
                edited = {adapter.document_key(path) for path in assembly_paths}
                drawing_models = {drawing.spec.model for drawing in drawings}
                selection = self._top_level_assemblies(assembly_models) | (assembly_models.keys() & drawing_models)
                for name in sorted(selection):
                    model = assembly_models[name]
                    if adapter.document_key(model.file) not in edited:
                        assembly_paths[model.file] = name
                assembly_scope = "automatic" if len(assembly_paths) > len(edited) else "edited"
            else:
                assembly_paths = self._review_assembly_paths(session, adapter, assemblies)
                assembly_scope = "requested"
            # Review measures independent scopes below, with the other native snapshots.
            validation = self._validation_snapshot()
            registered = {adapter.document_key(m.file) for m in drawings}
            dependencies = {name: model.deps for name, model in models.items()}
            native_drawings = self._unregistered_work_drawings(session, adapter, registered)
            entries, snapshots, drawing_inputs, review_models = [], [], {}, {}
            native_layout = adapter.capabilities().get("drawing.native_layout", "none")
            for index, model in enumerate(drawings, start=1):
                cached = (_before_cached_document and _before_document and _project_review
                          and _project_review.has_receipt(model.name))
                guard = _before_cached_document if cached else _before_document
                if guard:
                    guard(model.name)
                row = {"name": model.name, "file": str(model.file), "basis": "registered_plan",
                       "native": {"status": "unsupported"}, "pdf": {"status": "skipped"}}
                if plan_errors := [finding for finding in model.findings if finding["severity"] == "error"]:
                    row["plan_errors"] = plan_errors
                entries.append(row)
                if native_layout == "none":
                    continue
                try:
                    self._require_review_model_inputs(adapter, model.name, models, dependencies)
                    inputs = self._registered_drawing_inputs(session, adapter, model, models)
                except (CadError, OSError) as exc:
                    row["native"] = self._review_check_failed(exc)
                    continue
                destination = stage / f"{index:03}.pdf"
                if _project_review and _project_review.restore(model, models, inputs, row, destination):
                    snapshots.append(inputs)
                    review_models[model.file] = inputs.references[model.file]
                    drawing_inputs[model.file] = inputs
                    continue
                if cached:
                    # A receipt miss may require waiting. Refresh dirty flags and references after the wait.
                    _before_document(model.name)
                    try:
                        self._require_review_model_inputs(adapter, model.name, models, dependencies)
                        inputs = self._registered_drawing_inputs(session, adapter, model, models)
                    except (CadError, OSError) as exc:
                        row["native"] = self._review_check_failed(exc)
                        continue
                owner = models.get(model.spec.model)
                isolated = bool(_project_review and owner and owner.kind in ("part", "assembly")
                                and inputs.references.get(model.file) == {owner.file}
                                and not inputs.external.digests and not inputs.external.references)
                share = getattr(adapter, "project_part_review", None) if (
                    isolated and owner.kind == "part" and set(inputs.references) == {model.file}) else None
                with ExitStack() as handles:
                    review = None
                    try:
                        if share:
                            self._verify_working_native_inputs(adapter, inputs, "opening a project drawing", session=session)
                            review = handles.enter_context(share(model.file, inputs.references[model.file]))
                        native = self._verify_working_drawing_lengths(
                            session, adapter, model, inputs, capture_revision_content=True, review_annotations=True,
                            project_drawing=isolated, review=review)
                        row["native"] = {"status": "verified", **native}
                    except (CadError, OSError) as exc:
                        row["native"] = self._review_check_failed(exc)
                    owners = {model.file} | self._reference_closure(model.file, inputs.references)
                    try:
                        _, printing = self._verify_project_drawing_pdf(
                            session, adapter, model, inputs, owners, destination=destination, review_content=True,
                            review=review)
                        row["pdf"] = {"status": "verified", "file": destination.name, **printing}
                    except (CadError, OSError) as exc:
                        destination.unlink(missing_ok=True)
                        row["pdf"] = self._review_check_failed(exc)
                if row["native"]["status"] == "verified" or row["pdf"]["status"] == "verified":
                    snapshots.append(inputs)
                    review_models[model.file] = inputs.references[model.file]
                if row["pdf"]["status"] == "verified":
                    drawing_inputs[model.file] = inputs
                    if _project_review:
                        _project_review.remember(model, models, inputs, row, destination)
            native_receipts = self._native_pdf_receipts(session, adapter) if native_drawings else {}
            for path in native_drawings.values():
                if _before_document:
                    _before_document(path.name)
                row = {"name": path.name, "file": str(path), "basis": "native_file",
                       "native": {"status": "unsupported"}, "pdf": {"status": "skipped"}}
                entries.append(row)
                if adapter.delivers_drawing_pdf and (inputs := self._review_existing_drawing(
                        session, adapter, path, stage / f"{len(entries):03}.pdf", row,
                        receipt=native_receipts.get(adapter.document_key(path)))) is not None:
                    snapshots.append(inputs)
                    review_models[path] = inputs.references[path]
                    if row["pdf"]["status"] == "verified":
                        drawing_inputs[path] = inputs
            if assemblies is None and adapter.capabilities().get("bom.native", "none") != "none":
                selected = {adapter.document_key(path) for path in assembly_paths}
                for row in entries:
                    if Path(row["file"]) not in drawing_inputs or not row["native"].get("native_bom"):
                        continue
                    loaded = row["pdf"].get("loaded_native_references", {}).get(row["file"], ())
                    if len(loaded) != 1:
                        continue
                    (file,) = loaded
                    assembly = Path(file)
                    logical, _ = adapter.document_version(assembly.name)
                    key = adapter.document_key(assembly)
                    if (key in selected or not assembly.is_relative_to(session.work)
                            or Path(logical).suffix.casefold() != adapter.ext["assembly"].casefold()):
                        continue
                    registered_assembly = registered_assemblies.get(key)
                    assembly_paths[assembly] = (registered_assembly.name if registered_assembly
                                                else assembly.relative_to(session.work).as_posix())
                    selected.add(key)
                    assembly_scope = "automatic"
            drawn_keys = {adapter.document_key(path) for refs in review_models.values() for path in refs}
            missing_assembly_drawings = []
            pending = pending_native_drawings(entries)
            assembly_reviews = []
            for number, (path, name) in enumerate(assembly_paths.items(), 1):
                if _before_document:
                    _before_document(path.name)
                identity = adapter.document_key(path)
                model = registered_assemblies.get(identity)
                if model is not None and model.name not in drawn_models and identity not in drawn_keys:
                    missing_assembly_drawings.append({"name": model.name, "part_no": model.spec.part_no, "file": str(path)})
                reviewed, measured = self._review_assembly(
                    session, adapter, path, name, stage, number, entries, drawing_inputs, model, dependencies)
                assembly_reviews.append(reviewed)
                snapshots.extend(measured)
            coverage = self._project_mounting_checks(session, adapter, snapshots=snapshots)
            if coverage:
                validation["gates"]["mounting_coverage"] = all(row["passed"] for row in coverage.values())
            purchase_review_error = None
            if self.learned is not None:
                try:
                    references = stage_manufacturing_reviews(self.learned, session, stage, review_models,
                                                              assemblies=list(assembly_paths))
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    purchase_review_error = str(exc)
                else:
                    for row in entries + assembly_reviews:
                        if matched := references.get(Path(row["file"])):
                            row.update(matched)
            checked_inputs: dict[Path, str] = {}
            for inputs in snapshots:
                checked_inputs.update(self._verify_working_native_inputs(adapter, inputs, "finishing the review package", session=session))
                checked_inputs.update(inputs.external.digests)
            review_pdfs = {Path(row["file"]): row["pdf"]["file"] for row in entries if row["pdf"]["status"] == "verified"}
            flat_dxfs = self._stage_review_flat_dxfs(session, adapter, models, stage)
            calculations = self._stage_review_calculations(session, models, stage)
            pending_calculations = [row["name"] for row in calculations if row["status"] != "verified"
                                    or any(check["status"] != "matched" for check in row["parameter_checks"])]
            report = {"project": session.project, "change_id": session.id, "target": target.id,
                      "base_revision": session.base_revision, "gates": validation["gates"], "models": validation["models"],
                      "drawings": entries, "pending_native_drawings": pending,
                      "missing_part_drawings": validation["missing_part_drawings"],
                      **({"drawing_delivery": validation["drawing_delivery"]} if "drawing_delivery" in validation else {}),
                      "missing_assembly_drawings": missing_assembly_drawings,
                      **({"mounting_coverage": coverage} if coverage else {}),
                      **({"calculations": calculations, "pending_calculations": pending_calculations} if calculations else {}),
                      **({"sheet_metal_dxfs": flat_dxfs} if flat_dxfs else {}),
                      **({"purchase_review_error": purchase_review_error} if purchase_review_error else {}),
                      **({"assemblies": assembly_reviews, "assembly_review_scope": assembly_scope}
                         if assembly_reviews else {}),
                      **({"reference_map": session.reference_map} if session.reference_map else {}),
                      "edits": [edit_review_evidence(edit, session.work, checked_inputs, review_pdfs) for edit in session.edits]}
            if baseline is not None:
                def document_key(file: str):
                    relative = Path(file).relative_to(session.work)
                    if ".." in relative.parts:
                        raise ValueError("review document path escapes the workspace")
                    return relative.parent, adapter.document_version(relative.name)[0].casefold()

                try:
                    changes = compare_reviews(baseline, report, document_key)
                    regions = compare_assembly_interferences(baseline, report, document_key)
                except (KeyError, TypeError, ValueError) as exc:
                    raise CadError(SPEC_INVALID, "cannot compare the selected review evidence", hint=str(exc)) from exc
                report["comparison"] = {"baseline": "baseline/review.json", "baseline_sha256": baseline_sha256,
                                        "drawings": changes, "assembly_interferences": regions}
            for summary in report["models"]:
                item = models[summary["name"]]
                if (item.kind == "part" and isinstance(item.resolved, ResolvedPart)
                        and not item.needs_rebuild and not item.edited_outside_spec
                        and item.regen["status"] == "ok"
                        and (not adapter.tracks_native_specs or
                             (item.spec_basis_sha256 and checked_inputs.get(item.file) == item.spec_basis_sha256))):
                    if comparison := cad_mass_comparison(item.resolved.material, item.resolved.density, item.measured):
                        summary["density_review"] = comparison
                    if balance := mass_balance(item.resolved, item.measured):
                        summary["mass_balance"] = balance
                    if walls := rules.plate_clearances(item.resolved):
                        summary["profile_clearances"] = walls
                    if drills := rules.side_drill_clearances(item.resolved):
                        summary["side_drill_clearances"] = drills
                    if opposed := rules.opposed_drill_pairs(item.resolved):
                        summary["opposed_drill_pairs"] = opposed
            if "source_review" in validation:
                report["source_review"] = validation["source_review"]
            report["design_review"] = design_review(report)
            previews = render_sheet_previews(stage, entries)
            if previews:
                report["sheet_previews"] = previews
            _write_review_json(stage / "review.json", report)
            evidence_sha256 = _sha256(stage / "review.json")
            (stage / "review.html").write_text(review_html(report), encoding="utf-8")
            directory = session.out / stage.name.removeprefix(".")
            stage.rename(directory)
            try:
                signoff = release_gates.prepare(self, session, adapter, {
                    Path(row["file"]): [directory / row["pdf"]["file"]]
                    for row in entries if row["pdf"]["status"] == "verified"}, change_note)
            except (CadError, OSError) as exc:
                signoff = [{"error": str(exc)}]
        return {"ok": True, "report": str(directory / "review.html"), "evidence": str(directory / "review.json"),
                "evidence_sha256": evidence_sha256,
                "sheet_previews": [{**p, "file": str(directory / p["file"]), "pdf": str(directory / p["pdf"])}
                                   for p in previews],
                "design_review": report["design_review"],
                **({"source_review": report["source_review"]} if "source_review" in report else {}),
                "drawings": len(entries), "verified_pdfs": sum(row["pdf"]["status"] == "verified" for row in entries),
                "pending_native_drawings": pending, "missing_part_drawings": validation["missing_part_drawings"],
                **({"drawing_delivery": validation["drawing_delivery"]} if "drawing_delivery" in validation else {}),
                "missing_assembly_drawings": missing_assembly_drawings,
                **({"pending_mounting_coverage": [key for key, row in coverage.items() if not row["passed"]]}
                   if coverage else {}),
                **({"verified_sheet_metal_dxfs": sum(row["status"] == "verified" for row in flat_dxfs)} if flat_dxfs else {}),
                **({"verified_calculations": sum(row["status"] == "verified" for row in calculations),
                    "pending_calculations": pending_calculations} if calculations else {}),
                **({"assemblies": len(assembly_reviews)} if assembly_reviews else {}),
                **({"signoff": signoff} if signoff else {})}

    def _stage_review_calculations(self, session: ChangeSession, models: dict[str, Model], stage: Path) -> list[dict]:
        source_dir = session.work / "calcs"
        if source_dir.resolve() != source_dir:
            return [{"name": "calcs", **self._review_check_failed(ValueError("工作区计算书目录已重定向"))}]
        rows = []
        for source in sorted(source_dir.glob("*.json")):
            kind = calc_mod.saved_calculation_kind(source.stem)
            if kind is None:
                continue
            row = {"name": source.stem, "kind": kind}
            json_path = stage / "calcs" / source.name
            markdown = json_path.with_suffix(".md")
            try:
                if source.resolve() != source or not source.is_file():
                    raise ValueError("工作区计算书文件已重定向或缺失")
                raw = source.read_bytes()
                saved = json.loads(raw)
                verified = calc_mod.verify_calculation(saved, kind)
                bindings = {key: calc_mod.CalculationParameterBinding.model_validate(value)
                            for key, value in saved.get("parameter_bindings", {}).items()}
                recorded = calc_mod.bound_inputs(verified["inputs"], bindings, kind=kind)
                from ..calc import unmet_requirements
                if failed := unmet_requirements(verified):
                    raise ValueError(f"未满足计算书要求 {', '.join(failed)}")
                from .bound_calculations import _value
                checks = []
                for argument, binding in bindings.items():
                    try:
                        value = _value(models, binding)
                    except (AttributeError, KeyError, TypeError, ValueError):
                        value = None
                        status = "unavailable"
                    else:
                        status = "matched" if math.isclose(value, recorded[argument], rel_tol=0, abs_tol=1e-7) else "changed"
                    checks.append({"input": argument, **binding.model_dump(), "calculated": recorded[argument],
                                   "current": value, "status": status})
                json_path.parent.mkdir(exist_ok=True)
                json_path.write_bytes(raw)
                markdown.write_text(calc_mod.to_markdown(verified), encoding="utf-8")
                if source.resolve() != source or source.read_bytes() != raw:
                    raise ValueError("打包期间工作区计算书发生变化")
                row.update(status="verified", file=markdown.relative_to(stage).as_posix(),
                           evidence=json_path.relative_to(stage).as_posix(), sha256=_sha256(json_path),
                           parameter_checks=checks, selection=verified["selection"], warnings=verified["warnings"])
            except (CadError, OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as exc:
                for output in (json_path, markdown):
                    output.unlink(missing_ok=True)
                error = exc if isinstance(exc, (CadError, OSError, ValueError)) else ValueError(str(exc))
                row.update(self._review_check_failed(error))
            rows.append(row)
        return rows

    def _stage_review_flat_dxfs(self, session: ChangeSession, adapter: CadAdapter, models: dict[str, Model],
                                stage: Path) -> list[dict[str, Any]]:
        rows = []
        for name, model in sorted(models.items()):
            proof = model.extra.get("sheet_metal_dxf")
            if not proof:
                continue
            destination = stage / "flat-dxf" / f"{name}.dxf"
            try:
                source = model.file
                dxf = Path(proof["file"])
                if (not source.is_relative_to(session.work) or source.resolve() != source
                        or adapter.current_document(source) != source or str(source) != proof["source_file"]
                        or _sha256(source) != proof["source_sha256"]):
                    raise ValueError("钣金模型已变化，请按当前模型重新导出展开图")
                if not dxf.is_relative_to(session.out) or dxf.resolve() != dxf or _sha256(dxf) != proof["sha256"]:
                    raise ValueError("展开 DXF 的工作区路径或校验和已变化")
                destination.parent.mkdir(exist_ok=True)
                shutil.copyfile(dxf, destination)
                if _sha256(destination) != proof["sha256"] or _sha256(source) != proof["source_sha256"]:
                    raise ValueError("打包时钣金模型或展开 DXF 已变化")
            except (OSError, ValueError) as exc:
                destination.unlink(missing_ok=True)
                rows.append({"name": name, **self._review_check_failed(exc)})
            else:
                rows.append({**proof, "name": name, "status": "verified", "file": destination.relative_to(stage).as_posix()})
        return rows

    @staticmethod
    def _edited_assembly_paths(session: ChangeSession, adapter: CadAdapter) -> dict[Path, str]:
        """Select the current working assemblies from the applied edits and refresh receipts."""
        seen = set()
        paths = {}
        suffix = adapter.ext["assembly"].casefold()
        shared_suffix = any(extension.casefold() == suffix for kind, extension in adapter.ext.items() if kind != "assembly")
        for edit in reversed(session.edits):
            files = [edit["file"], *(row["file"] for row in edit.get("refreshed", ())), *edit.get("assembly_verification", {})]
            for file in files:
                candidate = session.work / file
                if Path(adapter.document_version(candidate.name)[0]).suffix.casefold() != suffix:
                    continue
                path = candidate.resolve()
                if not path.is_relative_to(session.work):
                    continue
                key = adapter.document_key(path)
                if key not in seen:
                    seen.add(key)
                    current = adapter.current_document(path)
                    if shared_suffix and (current is None or not current.resolve().is_relative_to(session.work)
                                          or adapter.inspect(current).get("kind") != "assembly"):
                        continue
                    selected = current or path
                    paths[selected] = selected.relative_to(session.work).as_posix()
        return dict(sorted(paths.items()))

    def _review_assembly_paths(self, session: ChangeSession, adapter: CadAdapter, assemblies: list[str]) -> dict[Path, str]:
        paths = {}
        registered = {model.file: model for model in self.models[session.id].values()}
        for name in assemblies:
            model = self.models[session.id].get(name)
            if model is not None:
                if model.kind != "assembly":
                    raise CadError(SPEC_INVALID, f"{name} is not an assembly")
                path = self._native_assembly_source(session, adapter, None, str(model.file))
            elif name in session.restored_native_models:
                path = self._native_assembly_source(session, adapter, name, None)
            else:
                path = self._native_assembly_source(session, adapter, None, name)
            if model := registered.get(path):
                model.require_current()
            paths.setdefault(path, name)
        return paths

    def _require_review_model_inputs(self, adapter: CadAdapter, name: str, models: dict[str, Model],
                                     dependencies: dict[str, set[str]], *,
                                     captured: dict[Path, str] | None = None) -> None:
        for dependency in sorted({name} | self._reference_closure(name, dependencies)):
            if (item := models.get(dependency)) is None:
                raise CadError(DOC_NOT_FOUND, f"{name} depends on the missing registered document {dependency}")
            item.require_current()
            if adapter.tracks_native_specs and not item.edited_outside_spec:
                digest = _sha256(item.file) if captured is None else captured.get(item.file)
                if not digest or item.spec_basis_sha256 != digest:
                    raise CadError(CHECKS_NOT_PASSED, f"{dependency} has changed since the registered document was saved")

    def _review_assembly(self, session: ChangeSession, adapter: CadAdapter, path: Path, name: str, stage: Path,
                         number: int, drawings: list[dict], drawing_inputs: dict[Path, WorkingNativeInputs],
                         model: Model | None, dependencies: dict[str, set[str]]
                         ) -> tuple[dict, list[WorkingNativeInputs]]:
        from ..bom_export import verify_workbook_drawing_rows

        caps = adapter.capabilities()
        native_interference = adapter.verifies_native_edit_interference and caps.get("interference.exact", "none") != "none"
        native_bom = caps.get("bom.native", "none") != "none"
        review = {"name": name, "file": str(path), "interference": {"status": "unsupported"}, "boms": []}
        if not path.resolve().is_relative_to(session.work):
            failure = self._review_check_failed(CadError(POLICY_DENIED, f"working assembly points outside the change session: {name}"))
            review.update(interference=failure, boms=[failure])
            return review, []
        if not path.is_file():
            failure = self._review_check_failed(CadError(DOC_NOT_FOUND, f"working assembly is missing: {name}"))
            review.update(interference=failure, boms=[failure])
            return review, []
        if model is not None:
            try:
                if model.file != path or adapter.current_document(path) != path:
                    raise CadError(CHECKS_NOT_PASSED, f"{path.name} differs from the current registered assembly")
                self._require_review_model_inputs(adapter, model.name, self.models[session.id], dependencies)
            except (CadError, OSError) as exc:
                failure = self._review_check_failed(exc)
                review.update(interference=failure, boms=[failure])
                return review, []
        snapshots = []
        inputs = None
        if native_interference or native_bom:
            try:
                inputs = self._prepare_native_readback(session, adapter, path)
                if model is not None:
                    self._require_review_model_inputs(adapter, model.name, self.models[session.id], dependencies,
                                                      captured=inputs.workspace_digests(session.work))
            except (CadError, OSError, ValueError) as exc:
                failure = self._review_check_failed(exc)
                review.update(interference=failure, boms=[failure])
                return review, snapshots
        try:
            if native_interference:
                measurement = self._interference_existing(session, adapter, path, inputs=inputs)
                loaded = {adapter.document_key(Path(file)) for file in measurement["references"]}
                placeholders = sorted(str(file) for file in session.placeholders.values() if adapter.document_key(file) in loaded)
                if placeholders:
                    measurement.update(method="exact_with_placeholders", known_placeholder_files=placeholders)
                incomplete = (measurement.get("partial_occurrence_paths") or measurement.get("unconfirmed_interferences")
                              or measurement["method"] != "exact")
                status = "incomplete" if incomplete else "verified"
                if not incomplete:
                    measured_interferences(name, measurement)
                review["interference"] = {"status": status, **measurement}
                snapshots.append(inputs)
            elif model is not None:
                measurement = self._measure_interference(model.name)  # 审图只汇总，不覆盖已记录的检查和豁免原因
                review["interference"] = {"status": "incomplete", **measurement}
        except (CadError, OSError, ValueError) as exc:
            review["interference"] = self._review_check_failed(exc)
        if model is not None:
            for kind, sites in (("mounting", model.spec.mounting_sites), ("insert", model.spec.insert_sites)):
                if sites:
                    try:
                        review[kind] = self._require_sites(session, adapter, self.models[session.id], model, kind)
                    except (CadError, OSError, ValueError) as exc:
                        review[kind] = self._review_check_failed(exc)

        related = [
            row for row in drawings
            if native_bom and row["native"].get("native_bom")
            and row["pdf"].get("loaded_native_references", {}).get(row["file"]) == [str(path)]
        ]
        parts_only = [(Path(row["file"]), row["pdf"]["native_sha256"][row["file"]], table) for row in related
                      for table in row["native"]["native_bom"].get("parts_only_review", ())]
        if parts_only:
            assert inputs is not None
            review["parts_only"] = self._review_assembly_parts_table(session, adapter, path, inputs, parts_only, stage, number)
            if any(item.get("workbook") for item in review["parts_only"]):
                snapshots.append(inputs)
        top_level = [Path(row["file"]) for row in related if not row["native"]["native_bom"].get("parts_only_review")]
        for index, drawing in enumerate([*top_level, None], 1):
            if drawing is None and any(bom["status"] == "verified" for bom in review["boms"]):
                break
            detail = {"status": "unsupported", **({"drawing": str(drawing)} if drawing is not None else {})}
            review["boms"].append(detail)
            if not native_bom and model is None:
                continue
            destination = stage / f"bom-{number:03}-{index:02}"
            bom_inputs = drawing_inputs[drawing] if drawing is not None else inputs
            try:
                result = self.export_bom(name=None if native_bom else model.name, file=str(path) if native_bom else None,
                                         drawing=str(drawing) if drawing is not None else None,
                                         destination=destination, inputs=bom_inputs)
                workbook = Path(result["file"])
                if match := result.get("drawing_bom_verification"):
                    with workbook.open("rb") as stream:
                        verify_workbook_drawing_rows(stream, match["rows"])
                detail.update(status="verified" if native_bom else "incomplete",
                              source=result.get("bom_source", "specification"), configuration=result.get("configuration"),
                              workbook=workbook.relative_to(stage).as_posix(), sha256=_sha256(workbook),
                              lines=result["lines"], findings=result["findings"],
                              **{key: result[key] for key in ("native_sha256", "drawing_bom_verification", "imported_sources")
                                 if key in result})
                if bom_inputs is not None:
                    snapshots.append(bom_inputs)
            except (CadError, OSError, ValueError) as exc:
                for workbook in destination.glob("*.xlsx"):
                    workbook.unlink()
                detail.update(self._review_check_failed(exc))
        return review, snapshots

    def _review_assembly_parts_table(self, session: ChangeSession, adapter: CadAdapter, path: Path,
                                     inputs: WorkingNativeInputs, tables: list[tuple[Path, str, dict]], stage: Path,
                                     number: int) -> list[dict]:
        from ..bom_export import write_parts_only_workbook
        from ..native_bom import native_leaf_occurrences, reconcile_parts_only_drawing

        operation = f"reading assembly occurrences for the parts-only BOM of {path.name}"
        try:
            self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            root = adapter.read_assembly_bom(path, inputs.references)
            checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session) | inputs.external.digests
            if root.file != path or root.kind != "assembly":
                raise CadError(CHECKS_NOT_PASSED, f"native assembly BOM readback does not match {path.name}")
            parts = [(row.file, row.configuration, row.instance) for row in native_leaf_occurrences(root)]
            if {file for file, _, _ in parts} - checked.keys():
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} BOM has unverified part files")
        except (CadError, OSError, ValueError) as exc:
            return [{"drawing": str(drawing), "feature": table["feature"], **self._review_check_failed(exc)}
                    for drawing, _, table in tables]

        results = []
        for index, (drawing, drawing_sha256, table) in enumerate(tables, 1):
            report = {"drawing": str(drawing), "drawing_sha256": drawing_sha256, "feature": table["feature"]}
            results.append(report)
            workbook = stage / f"parts-bom-{number:03}-{index:02}.xlsx"
            try:
                audit = reconcile_parts_only_drawing(table, root.configuration, parts)
                write_parts_only_workbook(workbook, audit)
                incomplete = audit["findings"] or audit["items_without_verified_balloon"]
                report.update(audit, status="incomplete" if incomplete else "verified", workbook=workbook.name,
                              sha256=_sha256(workbook), native_sha256={str(file): digest for file, digest in checked.items()})
            except (CadError, OSError, ValueError) as exc:
                workbook.unlink(missing_ok=True)
                report.update(self._review_check_failed(exc))
        return results

    def _review_existing_drawing(self, session: ChangeSession, adapter: CadAdapter, path: Path, pdf: Path,
                                 row: dict, *, receipt: dict | None = None) -> WorkingNativeInputs | None:
        operation = f"reading the saved native drawing {path.name}"
        try:
            path = self._work_file(str(path))
            inputs = self._prepare_native_readback(session, adapter, path)
            self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            direct = inputs.references[path]
            native = adapter.read_cold_native(path, direct)
            if (native.get("source") != "cad" or native.get("kind") != "drawing"
                    or Path(native.get("file", "")) != path):
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} did not reopen as the saved drawing")
            unresolved = native.get("unresolved_references", [])
            if unresolved or {Path(ref) for ref in native.get("references", ())} != direct:
                raise CadError(CHECKS_NOT_PASSED, f"{path.name} has unverified drawing references",
                               details={"expected_references": sorted(map(str, direct)),
                                        "references": native.get("references", []), "unresolved_references": unresolved})
            sheets = adapter.drawing_pdf_sheets(path)
            checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session)
        except (CadError, OSError, ValueError) as exc:
            row["native"] = self._review_check_failed(exc)
            return None

        row["native"] = {"status": "verified", "sheet_sizes_mm": sheets,
                         "native_sha256": {str(path): digest for path, digest in checked.items()},
                         "external_native_sha256": {str(path): digest for path, digest in inputs.external.digests.items()},
                         **{key: native[key] for key in ("view_count", "dimensions", "hole_callouts", "note_details", "note_texts",
                                                         "native_bom", "dangling", "dangling_annotations") if key in native}}
        try:
            self._check_visible_dangling(path, native)
            if adapter.cad == "solidworks" and native.get("title_metadata_cells") and native.get("ok", True) is True:
                # Preserve the cold-read link targets independently of the PDF
                # print checks. Imported sheets have no registered drawing plan.
                row["native"].update(file=str(path), name=path.stem, ok=True,
                                     title_metadata_cells=native["title_metadata_cells"])
        except CadError as exc:
            row["native"].update(self._review_check_failed(exc))
        try:
            owners = {path} | self._reference_closure(path, inputs.references)
            printing = self._export_work_pdf(adapter, path, pdf, (), inputs, expected_sheets=sheets, session=session,
                                             bom_table_layouts=tuple(native.get("native_bom_table_layouts", ())),
                                             review_content=True)
            if receipt and (checks := self._matching_ordinate_checks(receipt, inputs)):
                printing["ordinate_print_checks"] = verify_ordinate_print_replay(pdf, checks)
            proof = self._drawing_pdf_evidence(session, path, pdf, inputs, owners, printing)
            row["pdf"] = {"status": "verified", "file": pdf.name, **proof}
        except (CadError, OSError, ValueError) as exc:
            pdf.unlink(missing_ok=True)
            row["pdf"] = self._review_check_failed(exc)
        return inputs

    @staticmethod
    def _review_check_failed(exc: CadError | OSError | ValueError) -> dict[str, Any]:
        return {"status": "failed", "error": (exc.to_dict()["error"] if isinstance(exc, CadError)
                                               else {"code": NATIVE_ERROR, "message": str(exc)})}

    def _verify_working_drawing_lengths(self, session: ChangeSession, adapter: CadAdapter, model: Model,
                                        inputs: WorkingNativeInputs, *, require_bindings: bool = False,
                                        capture_revision_content: bool = False,
                                        review_annotations: bool = False, project_drawing: bool = False,
                                        review=None) -> dict[str, Any]:
        name, path, plan = model.name, model.file, model.resolved
        operation = f"verifying the native dimensions of {name}"
        self._verify_working_native_inputs(adapter, inputs, operation, session=session)
        planned = planned_drawing_lengths(plan)
        content = {}
        try:
            direct = inputs.references[path]
            combined = getattr(adapter, "read_project_drawing", None) if project_drawing else None
            if combined:
                layout, native = combined(path, direct, **({"review": review} if review is not None else {}))
            else:
                layout = adapter.read_published_drawing_layout(path, direct)
            verify_native_drawing_layout(layout, plan.sheet_size, plan.projection)
            if not combined:
                native = adapter.read_cold_native(path, direct)
            dimensions = self._read_native_drawing_lengths(native, path, direct, layout, plan,
                                                           model.extra.get("expects_overall_dimensions", False),
                                                           review_annotations=review_annotations)
            if adapter.cad == "solidworks" and (hole_diameters := verify_saved_hole_diameters(plan, native["dimensions"])):
                content["hole_diameters"] = hole_diameters
            if "sheet_metal_dimension_bindings" in native:
                content["sheet_metal_dimensions"] = verify_saved_sheet_metal_dimensions(plan, native)
            if adapter.cad == "solidworks" and (floors := verify_saved_section_floors(plan, native.get("section_floor_dimensions", []))):
                content["section_floor_dimensions"] = floors
            if adapter.cad == "solidworks":
                from ..adapters.solidworks.part_drawing_geometry import verify_saved_formed_pitch

                if pitch := verify_saved_formed_pitch(plan, native):
                    content["formed_hole_pitch"] = pitch
                grooves = verify_saved_section_floors(plan, native.get("groove_width_dimensions", []), grooves=True)
                if grooves:
                    content["groove_width_dimensions"] = grooves
                if distances := verify_saved_edge_distances(plan, native.get("edge_distances", [])):
                    content["edge_distances"] = distances
            if adapter.cad == "solidworks" and (shaft_diameters := verify_saved_shaft_diameters(plan, native.get("shaft_diameter_tolerances", []))):
                content["shaft_diameter_tolerances"] = shaft_diameters
            if bore_depths := native.get("shaft_bore_depths"):
                content["shaft_bore_depths"] = bore_depths
            if adapter.cad == "solidworks" and (finishes := verify_saved_pocket_floor_finishes(plan, native.get("pocket_floor_finishes", []))):
                content["pocket_floor_finishes"] = finishes
            if plan.face_notes:
                saved_face_notes = native.get("face_notes", [])
                verify_saved_face_notes(plan.face_notes, saved_face_notes)
                content["face_notes"] = saved_face_notes
            if review_annotations and "dangling_annotations" in native:
                content.update(dangling=native["dangling"], dangling_annotations=native["dangling_annotations"])
            if review_annotations and "note_details" in native:
                content["note_details"] = native["note_details"]
            if review_annotations and "hole_callouts" in native:
                content["hole_callouts"] = native["hole_callouts"]
            if review_annotations and (title_metadata := native.get("title_metadata_cells")):
                content["title_metadata_cells"] = title_metadata
            if capture_revision_content:
                content["native_notes"] = drawing_note_inventory(native)
                bom = drawing_bom_inventory(native, plan, required=model.extra.get("expects_native_bom", False))
                if bom is not None:
                    content["native_bom"] = bom
            if require_bindings:
                verify_drawing_length_measurements(planned, dimensions)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{name} failed native drawing verification", hint=str(exc)) from exc
        checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session)
        return {"ok": True, "name": name, "file": str(path), "layout": layout, "dimensions": dimensions,
                "native_sha256": {str(file): digest for file, digest in checked.items()},
                "external_native_sha256": {str(file): digest for file, digest in inputs.external.digests.items()},
                **content,
                **({"planned_lengths": planned} if require_bindings else {})}

    @staticmethod
    def _read_native_drawing_lengths(native, path, direct, layout, plan, expects_overall=False, *,
                                     review_annotations=False):
        if (native.get("source") != "cad" or native.get("kind") != "drawing" or Path(native.get("file", "")) != path
                or native.get("unresolved_references") or {Path(ref) for ref in native.get("references", [])} != direct):
            raise ValueError("drawing readback used a different native file or unverified model references")
        if len(layout["views"]) < len(plan.views) or native.get("view_count") != len(layout["views"]):
            raise ValueError(f"native view count does not cover the {len(plan.views)} planned views")
        if review_annotations:
            CadService._check_visible_dangling(path, native)
        bindings = native.get("overall_dimension_bindings")
        if bindings is None and expects_overall:
            raise ValueError("drawing lost its saved overall dimension bindings")
        return native_drawing_lengths(planned_drawing_lengths(plan), native.get("dimensions"), overall_bindings=bindings)

    @staticmethod
    def _check_visible_dangling(path: Path, native: dict) -> None:
        annotations = native.get("dangling_annotations", ())
        if any(row["visible"] and row["anchor_on_page"] is True for row in annotations):
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} has visible dangling drawing annotations",
                           hint="按图页、视图和原生标注名称检查失去关联的尺寸或引线。",
                           details={"dangling": native["dangling"], "dangling_annotations": annotations})

    def read_balloon_children(self, file: str, occurrence: str | None = None) -> dict[str, Any]:
        from ..native_bom import balloon_inventory

        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            adapter = target.adapter
            if adapter.cad != "solidworks":
                raise CadError(CAPABILITY_UNSUPPORTED, "balloon inventories require SolidWorks")
            path = self._native_assembly_source(session, adapter, None, file)
            self.drawing_pool.require_document_headroom(adapter, assembly=True)
            inputs = self._prepare_native_readback(session, adapter, path)
            operation = f"reading balloon targets of {path.name}"
            self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            root = adapter.read_assembly_bom(path, inputs.references)
            checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            if root.file != path or root.kind != "assembly":
                raise CadError(CHECKS_NOT_PASSED, "unexpected native balloon assembly")
            digests = checked | inputs.external.digests
            inventory = balloon_inventory(root, digests, occurrence)
            return dict(ok=True, production_release=False, file=str(path), configuration=root.configuration,
                        assembly_sha256=digests[path], **inventory)

    def capture_assembly_trial(self, file: str, *, solid_bounds=False, include_records=False) -> dict[str, Any]:
        """One admission, one cold document and one checked reference graph for both observations."""
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            adapter = target.adapter
            capture = getattr(adapter, "capture_assembly_trial", None)
            if not callable(capture):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot capture a combined assembly trial")
            path = self._native_assembly_source(session, adapter, None, file)
            self.drawing_pool.require_document_headroom(adapter, assembly=True)
            inputs = self._prepare_native_readback(session, adapter, path)
            return self._interference_existing(session, adapter, path, inputs=inputs, combined_bounds=solid_bounds,
                                               include_records=include_records)

    def read_assembly_structure(self, file: str, *, solid_bounds=False) -> dict[str, Any]:
        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            adapter = target.adapter
            reader = getattr(adapter, "read_assembly_structure", None)
            if not callable(reader):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read assembly occurrence poses")
            path = self._native_assembly_source(session, adapter, None, file)
            inputs = self._prepare_native_readback(session, adapter, path)
            operation = f"reading assembly structure in {path.name}"
            self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            allowed = self._reference_closure(path, inputs.references)
            report = reader(path, allowed, solid_bounds=True) if solid_bounds else reader(path, allowed)
            checked = self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            digests = checked | inputs.external.digests
            return dict(ok=True, production_release=False, **report,
                        native_sha256={str(p): digests[p] for p in sorted(allowed | {path})})

    def interference(self, name: str | None = None, *, file: str | None = None,
                     capture_slot_pose: bool = False, volume_probe: tuple[str, str] | None = None,
                     capture_pair: tuple[str, str] | None = None,
                     exemptions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """干涉检查，并把结果绑定当前模型记下来供发布门使用（带诊断探测的调用不记）。"""
        probe = capture_slot_pose or volume_probe is not None or capture_pair is not None
        if probe or (name is None) == (file is None):
            if exemptions:
                raise CadError(SPEC_INVALID, "exemptions 只用于普通的整装配干涉检查")
            return self._measure_interference(name, file=file, capture_slot_pose=capture_slot_pose,
                                              volume_probe=volume_probe, capture_pair=capture_pair)
        s = self._session()
        t = self._target(s.target_id)
        with t.lock:
            before = release_gates._documents(s, t.adapter, ("part", "assembly"))
            try:
                result = self._measure_interference(name, file=file)
            except Exception as exc:
                path = self._native_assembly_source(s, t.adapter, name, file)
                registered = {t.adapter.document_key(m.file) for m in self.models[s.id].values()}
                if path is not None and t.adapter.document_key(path) not in registered:  # 只对导入的装配
                    release_gates.record_failure(s, t.adapter, path, getattr(exc, "message", str(exc)))
                    if isinstance(exc, CadError):
                        exc.hint = f"{exc.hint or ''}；已记为“干涉未检查”，发布须由工程师签署确认".lstrip("；")
                raise
            path = self._native_assembly_source(s, t.adapter, name, file) or self._get(name).file
            record = release_gates.record_check(s, t.adapter, t.adapter.current_document(path) or path,
                                                result, before, exemptions)
        return {**result, "release_record": {
            "status": record["status"], "hits": record["hits"],
            **({"ignored": record["ignored"]} if "ignored" in record else {}),
            **({"pending": "豁免须由工程师在图纸签署中确认"} if any("reason" in h for h in record["hits"]) else {})}}

    def _measure_interference(self, name: str | None = None, *, file: str | None = None,
                              capture_slot_pose: bool = False, volume_probe: tuple[str, str] | None = None,
                              capture_pair: tuple[str, str] | None = None) -> dict[str, Any]:
        if capture_pair is not None and (not file or volume_probe is not None or capture_slot_pose
                                         or len(capture_pair) != 2 or not all(n.strip() for n in capture_pair)
                                         or len({n.casefold() for n in capture_pair}) != 2):
            raise CadError(SPEC_INVALID, "pair capture requires a file, two distinct names and no other probe")
        if volume_probe is not None and (not file or capture_slot_pose or len(set(volume_probe)) != 2
                                         or not all(n.strip() for n in volume_probe)):
            raise CadError(SPEC_INVALID, "volume probe requires a file and two distinct names without slot capture")
        if capture_slot_pose and file is None:
            raise CadError(SPEC_INVALID, "slot pose capture requires a saved workspace file")
        if (name is None) == (file is None):
            raise CadError(SPEC_INVALID, "provide either an assembly name or a workspace file")
        s = self._session()
        t = self._target(s.target_id)
        with t.lock:
            if (path := self._native_assembly_source(s, t.adapter, name, file)) is not None:
                if capture_pair is not None:
                    if not callable(getattr(t.adapter, "measure_pair_regions", None)):
                        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot capture pair regions")
                    self.drawing_pool.require_document_headroom(t.adapter, assembly=True)
                    t.adapter.require_idle_pair_session()
                    return self._interference_existing(s, t.adapter, path, capture_pair=capture_pair)
                if volume_probe is not None:
                    if not callable(getattr(t.adapter, "measure_volume_probe", None)):
                        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot probe interference volumes")
                    self.drawing_pool.require_document_headroom(t.adapter, assembly=True)
                    return self._interference_existing(s, t.adapter, path, volume_probe=volume_probe)
                if capture_slot_pose:
                    if not callable(getattr(t.adapter, "measure_slot_observation", None)):
                        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot measure slot poses")
                    self.drawing_pool.require_document_headroom(t.adapter, assembly=True)
                    return self._interference_existing(s, t.adapter, path, capture_slot_pose=True)
                return self._interference_existing(s, t.adapter, path)
            m = self._get(name)
            if m.kind != "assembly":
                raise CadError(SPEC_INVALID, f"{name} is not an assembly")
            m.require_current()
            native = t.adapter.measure_interference(m.file)
            if native is not None and m.spec.mounting_sites:
                targets = self._mounting_targets(s, t.adapter, self._models(), m.spec, m.resolved)
                native["mounting"] = self._measure_sites(s, t.adapter, m.file, m.spec.mounting_sites, targets)
            if native is not None and m.spec.insert_sites:
                targets = self._insert_targets(s, t.adapter, self._models(), m.spec, m.resolved)
                native["insert"] = self._measure_sites(s, t.adapter, m.file, m.spec.insert_sites, targets, kind="insert")
            if native is None and m.measured.get("source") == "cad" and "interferences" in m.extra:
                native = {"interferences": m.extra["interferences"]}
        if native is not None:
            method = "exact_with_placeholders" if native.get("placeholder_instances") else "exact"
            return {"ok": True, "method": method, "count": len(native["interferences"]), **native}
        pairs = aabb_interference(m.resolved)
        errs, rest = revolve_interference(m.resolved, pairs)  # 轴线平行的回转件对精确判断，判明不干涉的剔除
        bad = {e["target"] for e in errs}
        res = [q for q in pairs if f"{q['a']}~{q['b']}" in bad or q in rest]
        return {"ok": True, "method": "aabb(保守，可能误报；轴线平行的回转件按圆柱精确判断)", "count": len(res),
                "interferences": res}

    def _native_assembly_source(self, s: ChangeSession, adapter: CadAdapter, name: str | None, file: str | None) -> Path | None:
        if file is None and name in s.restored_native_models and name not in self._models():
            file = self._continued_native_models(s, adapter)[name]["file"]
        if file is None:
            return None
        path = self._work_file(file)
        logical, _ = adapter.document_version(path.name)
        if Path(logical).suffix.casefold() != adapter.ext["assembly"].casefold():
            raise CadError(SPEC_INVALID, f"{path.name} is not an assembly")
        if adapter.current_document(path) != path:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} is not the current saved assembly iteration")
        return path

    def _prepare_native_readback(self, s: ChangeSession, adapter: CadAdapter, path: Path) -> WorkingNativeInputs:
        dependencies = self._work_dependencies(adapter, root=path, session=s)
        try:
            order = list(TopologicalSorter(dependencies).static_order())
        except CycleError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"circular native references for {path.name}") from exc
        adapter.prepare_edit_measurement(list(reversed(order)))
        return self._working_native_inputs(adapter, path, dependencies, {}, (), None, session=s)

    def _interference_existing(self, s: ChangeSession, adapter: CadAdapter, path: Path, *,
                               required: set[Path] | None = None, inputs: WorkingNativeInputs | None = None,
                               capture_slot_pose: bool = False,
                               capture_pair: tuple[str, str] | None = None,
                               volume_probe: tuple[str, str] | None = None,
                               combined_bounds: bool | None = None, include_records=False) -> dict[str, Any]:
        if not adapter.verifies_native_edit_interference or adapter.capabilities().get("interference.exact", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot measure interference on a native workspace assembly")
        if inputs is None:
            inputs = self._prepare_native_readback(s, adapter, path)
        operation = f"measuring interference in {path.name}"
        self._verify_working_native_inputs(adapter, inputs, operation, session=s)
        allowed = self._reference_closure(path, inputs.references)
        if combined_bounds is not None:
            report, measurement = adapter.capture_assembly_trial(path, allowed, solid_bounds=combined_bounds)
            required = allowed
        elif capture_pair is not None:
            measurement = adapter.measure_pair_regions(path, capture_pair)
        elif volume_probe is not None:
            measurement = adapter.measure_volume_probe(path, volume_probe)
        elif capture_slot_pose:
            measurement = adapter.measure_slot_observation(path)
        else:
            measurement = adapter.measure_edit_interference(path, ())
        if measurement is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} did not provide native interference measurements")
        actual = {Path(ref) for ref in measurement["references"]}
        unexpected = actual - allowed
        missing = (allowed | (required or set())) - actual if required is not None or capture_slot_pose or volume_probe or capture_pair else set()
        if Path(measurement.get("file", "")) != path or unexpected or missing:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} interference measurement used unexpected native files",
                           hint=f"measured {measurement.get('file')!r}; missing {sorted(map(str, missing))}; "
                                f"unexpected {sorted(map(str, unexpected))}")
        checked = self._verify_working_native_inputs(adapter, inputs, operation, session=s) | inputs.external.digests
        digests = {str(ref): checked[ref] for ref in sorted(actual | {path})}
        method = "exact_with_placeholders" if measurement.get("placeholder_instances") else "exact"
        if capture_slot_pose:
            if method != "exact":
                raise CadError(CHECKS_NOT_PASSED, "slot observation cannot use placeholder components")
            measurement["slot_observation"]["parts"] = {
                name: dict(configuration=row["configuration"], sha256=checked[Path(row["file"])])
                for name, row in measurement["occurrences"].items()}
        result = {"ok": True, "method": method, "count": len(measurement["interferences"]), **measurement,
                  "native_sha256": digests, "workspace_file": path.relative_to(s.work).as_posix()}
        if combined_bounds is not None:
            from .trial_records import save_trial

            structure = dict(ok=True, production_release=False, **report, native_sha256=digests)
            return save_trial(s.out, structure, result, include_records=include_records)
        if capture_pair is not None:
            from ..pair_regions import bind_pair_snapshot

            try:
                result["pair_snapshot"] = bind_pair_snapshot(path.stem, capture_pair, result)
            except (KeyError, TypeError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"cannot bind saved pair measurement: {exc}") from exc
        return result

    def export_bom(self, name: str | None = None, profile: str = "default", fmt: str = "xlsx", *,
                   file: str | None = None, drawing: str | None = None, destination: Path | None = None,
                   inputs: WorkingNativeInputs | None = None) -> dict[str, Any]:
        """多级 BOM + 汇总 BOM + 采购清单 + 原材料汇总 + 下料明细，按 ERP 导入格式映射列。"""
        from .. import bom_export as bx

        if (name is None) == (file is None):
            raise CadError(SPEC_INVALID, "provide either an assembly name or a workspace file")
        if fmt not in ("xlsx", "csv"):
            raise CadError(SPEC_INVALID, f"format {fmt!r}: xlsx or csv")
        profiles = {**bx.PROFILES, **self.policy.bom_profiles}
        if profile not in profiles:
            raise CadError(SPEC_INVALID, f"unknown BOM profile {profile!r}", hint=f"可用：{sorted(profiles)}")
        prof = profiles[profile]
        bad = [f for _, f in prof["columns"] if f not in bx.FIELDS]
        if bad:
            raise CadError(SPEC_INVALID, f"profile {profile}: unknown fields {bad}", hint=f"可用字段：{bx.FIELDS}")
        coder = self._bom_coder()
        models = self._models()
        drawn = {models[x].resolved.part_no for d in models.values() if d.kind == "drawing"
                 for x in d.deps if x in models and models[x].kind != "drawing"}
        s = self._session()
        target = self._target(s.target_id)
        with target.lock:
            path = self._native_assembly_source(s, target.adapter, name, file)
            if path is None:
                m = self._get(name)
                if m.kind != "assembly":
                    raise CadError(SPEC_INVALID, f"{name} is not an assembly", hint="BOM 从装配导出")
                m.require_current()
                if drawing is not None or any(inst.source.native_members for inst in m.resolved.flattened().instances):
                    path = self._native_assembly_source(s, target.adapter, None, str(m.file))
            if path is None:
                out = destination if destination is not None else s.out
                out.mkdir(parents=True, exist_ok=True)
                res = bx.export(self._bom_node(f"asm:{name}"), out, name, fmt, prof, coder, drawn)
                native = {}
            else:
                drawing_path = self._work_file(drawing) if drawing is not None else None
                res, native = self._export_native_bom(s, target.adapter, path, fmt, prof, coder, drawn, drawing_path,
                                                      destination=destination, inputs=inputs)
        res["rules"] = rules.summarize(res["findings"])
        preview = {k: res[k] for k in ("summary", "purchase", "raw_material")}
        return {"ok": True, "files": res["files"], "file": res["files"][0], "lines": res["lines"], "profile": profile,
                "rules": res["rules"], "findings": res["findings"],
                "bom": res["summary"][:60], "purchase": preview["purchase"][:60], "raw_material": preview["raw_material"],
                "multilevel": [{k: r[k] for k in ("seq", "part_no", "title", "qty", "total_qty", "make_buy")}
                               for r in res["multilevel"][:120]], **native}

    def _bom_coder(self):
        from .. import bom_export as bx

        codes = bx.load_code_map(self.policy.bom_code_map) if self.policy.bom_code_map else None
        return bx.Coder(self.policy.bom_code_rules, codes)

    def _export_native_bom(self, s, adapter, path, fmt, profile, coder, drawn, drawing, *, destination=None, inputs=None):
        from .. import bom_export as bx
        from ..native_bom import drawing_bom_rows, read_native_bom

        if adapter.capabilities().get("bom.native", "none") == "none":
            raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read a native assembly BOM")
        if drawing is not None:
            logical, _ = adapter.document_version(drawing.name)
            if Path(logical).suffix.casefold() != adapter.ext["drawing"].casefold():
                raise CadError(SPEC_INVALID, f"{drawing.name} is not a drawing")
        if inputs is None:
            inputs = self._prepare_native_readback(s, adapter, drawing or path)
        if drawing is not None and inputs.references.get(drawing) != {path}:
            raise CadError(CHECKS_NOT_PASSED, f"{drawing.name} does not reference only the selected saved assembly {path.name}")
        operation = f"reading the BOM of {path.name}"
        self._verify_working_native_inputs(adapter, inputs, operation)
        root, bom, files, findings, rows = read_native_bom(adapter, path, inputs.references, drawing, coder)
        checked = self._verify_working_native_inputs(adapter, inputs, operation) | inputs.external.digests
        if files - checked.keys():
            raise CadError(CHECKS_NOT_PASSED, f"native BOM of {path.name} contains unverified files")
        relative = path.relative_to(s.work)
        out = destination.parent if destination is not None else s.out / "native-bom" / relative.parent
        out.mkdir(parents=True, exist_ok=True)
        name = Path(adapter.document_version(path.name)[0]).stem
        with TemporaryDirectory(prefix=".cadmcp-bom-", dir=out) as folder:
            staged = Path(folder) / "files"
            staged.mkdir()
            result = bx.export(bom, staged, name, fmt, profile, coder, drawn, include_stock=False)
            if destination is None:
                destination = out / f"{name}-{Path(folder).name.removeprefix('.cadmcp-bom-')}"
            staged.rename(destination)
        result["files"] = [str(destination / Path(file).name) for file in result["files"]]
        result["findings"].extend(findings)
        evidence = {"bom_source": "cad", "configuration": root.configuration, "workspace_file": relative.as_posix(),
                    "native_sha256": {str(file): checked[file] for file in sorted(files)}}
        if rows is not None:
            evidence["drawing_bom_verification"] = {"file": str(drawing), "sha256": checked[drawing], "rows": drawing_bom_rows(rows)}
        if s.source_paths:
            from ..learn.review import imported_bom_sources

            if imported := imported_bom_sources(s, adapter, root, checked, rows or ()):
                evidence["imported_sources"] = imported
        return result, evidence

    def _bom_node(self, source: str, _depth: int = 0) -> Any:
        from .. import bom_export as bx
        if _depth > 20:
            raise CadError(SPEC_INVALID, "assembly nesting deeper than 20 (cycle?)")
        kind, _, ref = source.partition(":")
        models = self._models()
        if kind == "asm":
            a = models[ref].resolved
            n = bx.Node(source, "assembly", a.part_no, a.title, unit_mass_kg=a.mass_kg)
            # 装配图上的序号（序号按气泡顺时针编号，BOM 跟图纸走）
            drw = next((d.resolved for d in models.values() if d.kind == "drawing"
                        and getattr(d.resolved, "model", None) == ref and d.resolved.bom), None)
            items = {r["part_no"]: r["item"] for r in drw.bom} if drw else {}
            for r in a.bom():
                src = r.get("source") or ""
                if src.startswith(("part:", "asm:", "lib:")):
                    c = self._bom_node(src, _depth + 1)
                else:
                    c = bx.Node(src, r["kind"], r["part_no"], r["title"], r["spec"], r["material"], r["unit_mass_kg"])
                if r.get("note"):
                    c.note = r["note"]
                c.item = items.get(r["part_no"])
                n.children.append((c, r["qty"]))
            return n
        if kind == "part":
            p = models[ref].resolved
            vendor = next((v.strip() for k, v in p.properties.items() if property_key(k) == "vendor"), "")
            n = bx.Node(source, part_bom_kind(p.category), p.part_no, p.title, material=p.material,
                        unit_mass_kg=_part_mass_kg(p, models[ref].measured),
                        surface_treatment=p.surface_treatment or "", part=p, vendor=vendor,
                        spec="×".join(f"{v:g}" for v in (round(x, 1) for x in p.bbox.size)))
            blank = models.get(f"{ref}_BLANK")
            if p.casting and not p.casting.get("blank") and blank:
                b = blank.resolved
                n.children.append((bx.Node(f"part:{ref}_BLANK", "blank", b.part_no, b.title, material=b.material,
                                           unit_mass_kg=_part_mass_kg(b, blank.measured),
                                           spec=b.properties.get("毛坯类型", "铸件")), 1))
            return n
        lp = self.library.get(ref)
        item = self.library.items[lp.code]
        pn = lp.code + "".join(f"-{k}{v:g}" for k, v in lp.parameters.items())
        spec = " ".join(x for x in (lp.model, lp.properties.get("规格", "")) if x)
        return bx.Node(source, lp.category, pn, lp.title, spec=spec, unit_mass_kg=lp.mass_kg,
                       vendor=item.get("vendor", "") if item.get("vendor") != "generic" else "", lib_code=pn,
                       material=lp.properties.get("材料", ""))

    def export(self, name: str, fmt: str) -> dict[str, Any]:
        m = self._get(name)
        s = self._session()
        out = s.out / f"{name}.{fmt}"
        target = self._target(s.target_id)
        with target.lock:
            m.require_current()
            path = target.adapter.export(m.file, fmt, out)
        return {"ok": True, "file": str(path)}

    def _capture_external_snapshot(self, adapter, direct, *private_roots):
        try:
            return ExternalNativeReferences.capture(self.policy, direct, adapter.reference_paths, private_roots)
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc

    def _verify_external_snapshot(self, snapshot: ExternalNativeReferences | None, paths=None) -> None:
        if snapshot is not None:
            try:
                snapshot.verify(self.policy, paths)
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc

    @staticmethod
    def _release_export_inputs(source: Path, release: Path, records: dict, hashes: dict[str, str],
                               outside: ExternalNativeReferences | None):
        references, checked, external = {}, {}, set()
        pending = [source]
        while pending:
            document = pending.pop()
            if document in checked:
                continue
            key = document.relative_to(release).as_posix()
            record = records.get(key, {})
            digest = _sha256(document)
            expected = hashes.get(key) or record.get("sha256")
            if expected is not None and digest != expected:
                raise CadError(CHECKS_NOT_PASSED, f"released file {key} differs from its recorded SHA-256")
            checked[document] = digest
            if key in records:
                internal = {(release / item).resolve() for item in record["internal"]}
                if any(not item.is_relative_to(release) or not item.is_file() for item in internal):
                    raise CadError(CHECKS_NOT_PASSED, f"invalid packaged references for {key}")
                direct = {Path(item).resolve() for item in record["external"]}
                external.update(direct)
                references[document] = internal | direct
                pending.extend(internal)
        if outside is not None:
            external = outside.reachable(external)
            references.update({owner: children for owner, children in outside.references.items() if owner in external})
        return references, checked, external

    def _verify_release_assembly_boms(self, adapter, release, records, hashes, outside, declared):
        from .. import bom_export as bx
        from ..native_bom import drawing_bom_rows, read_native_bom

        def is_kind(relative, kind):
            logical, _ = adapter.document_version(Path(relative).name)
            return Path(logical).suffix.casefold() == adapter.ext[kind].casefold()

        def label(path):
            return path.relative_to(release).as_posix() if path.is_relative_to(release) else str(path)

        results = {}
        drawings = sorted(relative for relative in hashes if is_kind(relative, "drawing"))
        if declared.keys() - set(drawings):
            raise CadError(CHECKS_NOT_PASSED, "published assembly drawing is missing from the native package")
        for relative in drawings:
            record = records.get(relative)
            if record is None:
                raise CadError(CHECKS_NOT_PASSED, f"missing verified native references for {relative}")
            internal, external = set(record["internal"]), set(record["external"])
            assembly_links = {name for name in internal | external if is_kind(name, "assembly")}
            if relative not in declared and not assembly_links:
                continue
            if len(assembly_links) != 1 or assembly_links != internal or external:
                raise CadError(CHECKS_NOT_PASSED, f"{relative} must reference one assembly in the release for BOM verification")
            (assembly,) = assembly_links
            if relative in declared and declared[relative] != assembly:
                raise CadError(CHECKS_NOT_PASSED, f"{relative} BOM references a different assembly than the registered drawing")
            drawing_path, assembly_path = release / relative, release / assembly
            references, checked, external_files = self._release_export_inputs(drawing_path, release, records, hashes, outside)
            self._verify_external_snapshot(outside, external_files)
            external_digests = {ref: outside.digests[ref] for ref in external_files} if outside is not None else {}
            adapter.require_cold_external_references(checked.keys() | external_files)
            coder = self._bom_coder()
            root, bom, files, findings, rows = read_native_bom(adapter, assembly_path, references, drawing_path, coder)
            if files - (checked.keys() | external_digests.keys()):
                raise CadError(CHECKS_NOT_PASSED, f"archived BOM for {relative} contains unverified inputs")
            self._verify_external_snapshot(outside, external_files)
            if any(not file.is_file() or _sha256(file) != digest for file, digest in checked.items()):
                raise CadError(CHECKS_NOT_PASSED, f"native release files changed while verifying BOM for {relative}")
            workbook = release / assembly_bom_filename(relative)
            if workbook.exists() or not workbook.resolve().is_relative_to(release):
                raise CadError(CHECKS_NOT_PASSED, f"release BOM workbook path is already occupied for {relative}")
            workbook.parent.mkdir(parents=True, exist_ok=True)
            export = bx.export(bom, workbook.parent, workbook.stem.removesuffix("_BOM"), "xlsx",
                               bx.PROFILES["default"], coder, None, include_stock=False)
            used = files | {drawing_path}
            proof = {"assembly": assembly, "configuration": root.configuration,
                     "native_sha256": {label(file): checked[file] for file in sorted(used & checked.keys())},
                     "external_native_sha256": {str(file): external_digests[file] for file in sorted(used & external_digests.keys())},
                     "rows": drawing_bom_rows(rows, label), "findings": [*export["findings"], *findings],
                     "workbook": {"file": label(workbook), "sha256": _sha256(workbook)}}
            try:
                verify_bom_workbook(release, relative, proof)
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"cannot verify the released BOM workbook for {relative}", hint=str(exc)) from exc
            results[relative] = proof
        return results

    def _verify_release_tolerance_frames(self, adapter, release, records, hashes, outside, published, plans):
        for name, (model, expected, datum_labels, expected_finishes) in plans.items():
            relative, master = published[name], published[model]
            path = release / relative
            references, checked, external = self._release_export_inputs(path, release, records, hashes, outside)
            expected_refs = {release / master}
            if references.get(path) != expected_refs or not {relative, master} <= hashes.keys():
                raise CadError(CHECKS_NOT_PASSED, f"{relative} does not reference its registered release model")
            self._verify_external_snapshot(outside, external)
            adapter.require_cold_external_references(checked.keys() | external)
            drawing = adapter.read_cold_tolerance_drawing(path, expected_refs)
            if (drawing.get("source") != "cad" or drawing.get("kind") != "drawing"
                    or Path(drawing.get("file", "")).resolve() != path or drawing.get("unresolved_references") != []
                    or {Path(ref).resolve() for ref in drawing.get("references", ())} != expected_refs):
                raise CadError(CHECKS_NOT_PASSED, f"could not verify the archived native drawing and its model for {relative}")
            rows = drawing.get("tolerance_frames")
            datum_tags = drawing.get("datum_tags", [])
            surface_finishes = drawing.get("surface_finishes", [])
            try:
                verify_tolerance_frames(expected, rows)
                verify_datum_tags(datum_labels, datum_tags, expected)
                verify_surface_finishes(expected_finishes, surface_finishes)
            except (ValueError, OverflowError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"native tolerance verification failed for {relative}", hint=str(exc)) from exc
            self._verify_external_snapshot(outside, external)
            records[relative]["drawing_tolerance_verification"] = {
                "expected_frames": expected,
                "native_frames": rows,
                "expected_datum_labels": datum_labels,
                "datum_tags": datum_tags,
                "expected_surface_finishes": expected_finishes,
                "surface_finishes": surface_finishes,
                "native_sha256": {file.relative_to(release).as_posix(): digest for file, digest in sorted(checked.items())},
                "spec_sha256": {spec: _sha256(release / spec) for spec in (f"{name}.spec.json", f"{model}.spec.json")},
                "external_native_sha256": {str(file): outside.digests[file] for file in sorted(external)} if outside else {},
            }

    def _deliver_release_steps(self, adapter, validator, release, records, hashes, outside, published, plans):
        results = {}
        for name, (plan, required) in plans.items():
            relative = published[name]
            source = release / relative
            references, checked, external = self._release_export_inputs(source, release, records, hashes, outside)
            approved = {release / published[model] for model in required}
            if checked.keys() != approved or external:
                raise CadError(CHECKS_NOT_PASSED, f"STEP inputs for {name} differ from its registered model graph")
            specs = {f"{model}.spec.json": _sha256(release / f"{model}.spec.json") for model in sorted(required)}
            filename = step_filename(relative)
            output = release / filename
            if output.exists() or not output.resolve().is_relative_to(release):
                raise CadError(CHECKS_NOT_PASSED, f"release STEP path is already occupied for {relative}")
            output.parent.mkdir(parents=True, exist_ok=True)
            written = adapter.export_published(source, "step", output, release, references)
            if written.resolve() != output or output.resolve() != output or not output.is_file() or not output.stat().st_size:
                raise CadError(NATIVE_ERROR, f"CAD did not write the expected STEP for {relative}")
            digest = _sha256(output)
            try:
                geometry = validator.inspect_step(output, plan)
                if geometry.get("solid_count") != len(plan["instances"]):
                    raise ValueError("independent reimport reported a different number of solids")
            except (OSError, ValueError, CadError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"published STEP geometry differs from the registered design for {name}",
                               hint=str(exc)) from exc
            if _sha256(output) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"STEP changed during independent reimport for {relative}")
            if any(_sha256(path) != expected for path, expected in checked.items()):
                raise CadError(CHECKS_NOT_PASSED, f"native files changed while verifying STEP for {relative}")
            results[relative] = {"step": {"file": filename, "sha256": digest}, "engine": validator.info(), "geometry": geometry,
                                 "native_sha256": {path.relative_to(release).as_posix(): expected for path, expected in sorted(checked.items())},
                                 "spec_sha256": specs}
        return results

    def _deliver_release_flat_dxfs(self, adapter: CadAdapter, release: Path, records: dict, hashes: dict[str, str],
                                   outside: ExternalNativeReferences | None, published: dict[str, str],
                                   names: list[str]) -> dict[str, dict]:
        results = {}
        for name in names:
            relative = published[name]
            source = release / relative
            refs, checked, external = self._release_export_inputs(source, release, records, hashes, outside)
            if checked.keys() != {source} or external or refs.get(source):
                raise CadError(CHECKS_NOT_PASSED, f"flat-pattern DXF requires a self-contained part for {relative}")
            filename = flat_dxf_filename(relative)
            output = release / filename
            try:
                if output.exists() or output.resolve() != output:
                    raise ValueError("release DXF path is already occupied or redirected")
                output.parent.mkdir(parents=True, exist_ok=True)
                written = adapter.export_published(source, "dxf", output, release, {source: set()})
                if written.resolve() != output or output.resolve() != output:
                    raise ValueError("CAD did not write the expected DXF file")
                inspected = inspect_flat_dxf(output)
                if inspected["insertion_units"] != 4:
                    raise ValueError("flat-pattern DXF must declare millimeters")
                if adapter.current_document(source) != source or _sha256(source) != checked[source]:
                    raise ValueError("source part changed during DXF export")
                results[relative] = {"file": filename, "sha256": _sha256(output), "source_sha256": checked[source], **inspected}
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"could not verify the archived flat-pattern DXF for {relative}", hint=str(exc)) from exc
        return results

    def pack_release(self, project: str, revision: str) -> dict[str, Any]:
        from ..delivery import package_release

        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            if not target.adapter.tracks_native_specs:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{target.adapter.cad} cannot verify native delivery packages")
            release = PublishedRevision.read(self.policy, project, revision, session.release_root)
            destination = session.out / "deliveries" / project / revision
            return package_release(target.adapter, self.policy, release, destination)

    def receive_delivery(self, path: str) -> dict[str, Any]:
        from ..delivery import receive_delivery

        session = self._session()
        target = self._target(session.target_id)
        with target.lock:
            if not target.adapter.tracks_native_specs:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{target.adapter.cad} cannot verify native delivery packages")
            return receive_delivery(target.adapter, self.policy, Path(path).resolve(), session.out / "received")

    def export_release(self, path: str, fmt: str) -> dict[str, Any]:
        s = self._session()
        t = self._target(s.target_id)
        source = Path(path).resolve()
        self.policy.check_read(source)
        release_root = next((root for root in self.policy.release_roots() if source.is_relative_to(root)), None)
        if release_root is None:
            raise CadError(POLICY_DENIED, f"{source} is outside the release directory")
        rel = source.relative_to(release_root)
        if len(rel.parts) < 3 or not source.is_file():
            raise CadError(DOC_NOT_FOUND, f"published native file not found: {source}")
        if fmt not in {"step", "pdf", "dxf", "svg", "json"}:
            raise CadError(SPEC_INVALID, f"unsupported export format {fmt!r}")
        project, revision, *_ = rel.parts
        release = release_root / project / revision
        manifest = release / "change_report.json"
        if not manifest.is_file():
            raise CadError(DOC_NOT_FOUND, f"release manifest not found: {manifest}")
        self.policy.check_read(manifest)
        if manifest.resolve().parent != release:
            raise CadError(CHECKS_NOT_PASSED, f"release manifest points outside {release}")
        report = json.loads(manifest.read_text(encoding="utf-8"))
        if (report.get("project"), report.get("revision")) != (project, revision):
            raise CadError(CHECKS_NOT_PASSED, f"release manifest does not identify {release}")

        owner = source.relative_to(release).as_posix()
        hashes = report.get("native_sha256") or {}
        records = report.get("release_references") or {}
        native_name, _ = t.adapter.document_version(source.name)
        output = s.out / "releases" / rel / f"{Path(native_name).stem}.{fmt}"
        self.policy.check_write(output)
        with t.lock:
            if (hashes and owner not in hashes) or t.adapter.current_document(source) != source:
                raise CadError(DOC_NOT_FOUND, f"{source} is not a current document of release {revision}")
            version = t.adapter.file_version(source)
            if version is None:
                raise CadError(DOC_NOT_FOUND, f"{source} is not a {t.adapter.cad} file readable by target {t.id}")
            decide_open(*version, t.adapter.cad, t.adapter.version, False, self.policy.allow_upgrade_save)

            drawing_record = records.get(owner, {})
            companion = None
            if fmt == "pdf":
                try:
                    drawing_name = next((name for name, rel in report.get("published_files", {}).items() if rel == owner), None)
                    index, key = (report.get("native_drawing_pdfs", {}), owner) if drawing_name is None else (
                        report.get("published_pdfs", {}), drawing_name)
                    if key in index or {"drawing_pdf", "drawing_pdf_inspection"} & drawing_record.keys():
                        companion = verify_companion_pdf(release, owner, drawing_record, drawing_name)
                        if key in index and companion[0].relative_to(release).as_posix() != index[key]:
                            raise ValueError(f"archived PDF differs from its release index for {owner}")
                except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"cannot verify archived PDF for {source.name}", hint=str(exc)) from exc

            try:
                direct_all = {Path(ref).resolve() for row in records.values() for ref in row.get("external", ())}
                outside = ExternalNativeReferences.read(report, release, direct_all)
                references, checked, external = self._release_export_inputs(source, release, records, hashes, outside)
            except (KeyError, TypeError, AttributeError, OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid external references for {source.name}", hint=str(exc)) from exc
            self._verify_external_snapshot(outside, external)
            native_print = None
            if fmt == "pdf" and ("verified_native_print_drawings" in report or "native_print_verification" in drawing_record):
                try:
                    native_print = verify_native_print_evidence(report, outside).get(owner)
                except (KeyError, TypeError, AttributeError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"cannot verify archived native print for {source.name}", hint=str(exc)) from exc
            if fmt == "pdf" and ("verified_native_drawing_layouts" in report or "native_drawing_layout" in drawing_record):
                try:
                    verify_drawing_layout_evidence(report, outside)
                except (KeyError, TypeError, AttributeError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"cannot verify archived native drawing layout for {source.name}",
                                   hint=str(exc)) from exc
            dimension_verification = None
            if fmt == "pdf" and ("verified_drawing_dimensions" in report or "drawing_dimension_verification" in drawing_record):
                try:
                    dimension_verification = verify_drawing_dimension_evidence(report, outside).get(owner)
                    if dimension_verification is not None:
                        for filename, digest in dimension_verification["spec_sha256"].items():
                            if _sha256(_file(release, filename)) != digest:
                                raise ValueError(f"archived specification {filename} differs from the native dimension evidence")
                except (OSError, KeyError, TypeError, AttributeError, ValueError, OverflowError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"cannot verify archived native drawing dimensions for {source.name}",
                                   hint=str(exc)) from exc
            regeneration = None
            if fmt == "pdf" and ("regenerated_drawings" in report or "drawing_regeneration_verification" in drawing_record):
                try:
                    regeneration = verify_drawing_regeneration(report, outside).get(owner)
                except (KeyError, TypeError, AttributeError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"cannot verify archived drawing regeneration for {source.name}",
                                   hint=str(exc)) from exc

            output.parent.mkdir(parents=True, exist_ok=True)
            print_check = None
            comparison = None
            with TemporaryDirectory(prefix=".cadmcp-export-", dir=output.parent) as folder:
                staged = Path(folder) / output.name
                written = t.adapter.export_published(source, fmt, staged, release, references)
                if written.resolve() != staged.resolve() or not staged.is_file() or not staged.stat().st_size:
                    raise CadError(NATIVE_ERROR, f"CAD did not write the expected {fmt} output for {source}")
                digest = _sha256(staged)
                inspection = native_print["inspection"] if native_print is not None else drawing_record.get("drawing_pdf_inspection")
                if fmt == "pdf":
                    label = f"released PDF for {source.name}"
                    if inspection:
                        if "planned_size_mm" in inspection:
                            print_check = self._inspect_pdf(staged, inspection["planned_size_mm"], label,
                                                            views=inspection.get("planned_views"))
                            if "planned_projection" in inspection:
                                print_check["planned_projection"] = inspection["planned_projection"]
                        else:
                            print_check = self._inspect_native_pdf(staged, inspection["native_sheet_sizes_mm"], label)
                    tables, balloons = t.adapter.read_drawing_bom_print_geometry(source, references.get(source, set()))
                    tables = tables or (inspection or {}).get("bom_print_checks", ())
                    if geometry := self._inspect_drawing_print_details(staged, label, tables, balloons):
                        print_check = {**(print_check or {}), **geometry}
                    targets = (inspection or {}).get("saved_pilot_notes", ())
                    slots = (inspection or {}).get("saved_slot_notes", ())
                    if targets or slots:
                        print_check.update(self._replay_released_pilots(
                            t.adapter, source, references.get(source, set()), staged, targets, slots))
                    if targets := (inspection or {}).get("through_hole_frame_targets"):
                        self._check_hole_frame(staged, None, print_check, targets=targets)
                        for check, original in zip(print_check["through_hole_frame_checks"],
                                                   inspection["through_hole_frame_checks"], strict=True):
                            if original["status"] == "clear" and check["status"] != "clear":
                                raise CadError(CHECKS_NOT_PASSED, f"missing through-hole frame evidence for {source.name}")
                            if ((original.get("view_edge") or {}).get("status") == "clear"
                                    and (check.get("view_edge") or {}).get("status") != "clear"):
                                raise CadError(CHECKS_NOT_PASSED, f"missing through-hole view edge evidence for {source.name}")
                    if targets := (inspection or {}).get("leader_clearance_targets"):
                        self._check_leaders(staged, None, print_check, targets=targets)
                    if ordinate := (inspection or {}).get("ordinate_print_checks"):
                        try:
                            print_check["ordinate_print_checks"] = verify_ordinate_print_replay(staged, ordinate)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, f"re-exported PDF for {source.name} failed the ordinate print check",
                                           hint=str(exc)) from exc
                if companion is not None:
                    reference_pdf, reference_digest = companion
                    try:
                        comparison = {**compare_drawing_pdf(reference_pdf, staged), "archived_pdf_sha256": reference_digest}
                        if _sha256(reference_pdf) != reference_digest:
                            raise ValueError(f"{reference_pdf.name} changed during PDF comparison")
                    except (OSError, ValueError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"re-exported PDF for {source.name} failed the archive comparison",
                                       hint=str(exc)) from exc
                if any(not doc.is_file() or _sha256(doc) != original_digest for doc, original_digest in checked.items()):
                    raise CadError(CHECKS_NOT_PASSED, f"native release files changed while exporting {source}")
                self._verify_external_snapshot(outside, external)
                if _sha256(staged) != digest:
                    raise CadError(CHECKS_NOT_PASSED, f"exported {fmt} changed during validation for {source.name}")
                staged.replace(output)
        return {"ok": True, "file": str(output), "source_file": str(source), "revision": revision,
                "source_sha256": checked[source], "sha256": digest,
                **({"external_native_references_verified": outside is not None} if external else {}),
                **({"external_native_sha256": {str(ref): outside.digests[ref] for ref in sorted(external)}} if external and outside else {}),
                **({"drawing_regeneration_verification": regeneration} if regeneration is not None else {}),
                **({"drawing_dimension_verification": dimension_verification} if dimension_verification is not None else {}),
                **({"pdf_comparison": comparison} if comparison is not None else {}),
                **({"pdf_inspection": print_check} if print_check is not None else {})}

    @staticmethod
    def _inspect_pdf(pdf: Path, sheet_size, label: str, *, views: list[dict] | None = None) -> dict[str, Any]:
        try:
            evidence = inspect_drawing_pdf(pdf, tuple(sheet_size), expected_views=views)
            for measured, view in zip(evidence.get("printed_views", ()), views or (), strict=True):
                if "native_outline_mm" in view:
                    measured.update(native_outline_mm=view["native_outline_mm"], layout_size_mm=view["layout_size_mm"])
            return {**evidence, "planned_size_mm": list(sheet_size),
                    **({"planned_views": views} if views is not None else {})}
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} failed print validation", hint=str(exc)) from exc

    @staticmethod
    def _inspect_native_pdf(pdf: Path, sheets, label: str) -> dict[str, Any]:
        try:
            return {**inspect_native_drawing_pdf(pdf, sheets), "native_sheet_sizes_mm": sheets}
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} failed print validation", hint=str(exc)) from exc

    @staticmethod
    def _inspect_bom_pdf(pdf: Path, tables, label: str, *, review_content: bool = False) -> list[dict]:
        try:
            return verify_bom_print(pdf, tables, review_content=review_content)
        except BomPrintError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}",
                           details={"bom_print_checks": exc.checks}) from exc
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} failed BOM print validation", hint=str(exc)) from exc

    @staticmethod
    def _inspect_balloon_frames(pdf: Path, balloons, label: str, *, review: bool) -> list[dict]:
        try:
            checks = inspect_balloon_frame_pages(pdf, balloons)
            if not review:
                verify_balloon_frame_checks(checks)
            return checks
        except BalloonFramePrintError as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}",
                           details={"balloon_frame_print_checks": exc.checks}) from exc
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label} failed BOM balloon frame validation", hint=str(exc)) from exc

    @staticmethod
    def _check_leaders(pdf, plan, inspection, *, review=False, targets=None):
        from ..leader_clearance import inspect_leaders, leader_targets

        if targets is None:
            targets = leader_targets(plan)
        if targets:
            checks = inspect_leaders(pdf, targets, inspection)
            inspection["leader_clearance_targets"] = targets
            inspection["leader_clearance_checks"] = checks
            if not review and any(c["status"] != "clear" for c in checks):
                raise CadError(CHECKS_NOT_PASSED, f"{pdf.name} has unresolved leader clearance",
                               hint="核对序号引线和外形尺寸线、凸台文字与视图轮廓、通孔引线与凸台圆边",
                               details={"leader_clearance_checks": checks})

    @staticmethod
    def _check_hole_frame(pdf, plan, inspection, *, review=False, targets=None):
        from ..hole_frame import hole_frame_targets, replay_hole_frame

        if targets is None:
            targets = hole_frame_targets(plan) if getattr(plan, "dims", None) else []
        checks = replay_hole_frame(pdf, targets)
        if checks:
            inspection["through_hole_frame_targets"] = targets
            inspection["through_hole_frame_checks"] = checks
            if not review and any(row["status"] == "view_edge_conflict" for row in checks):
                raise CadError(CHECKS_NOT_PASSED, f"{pdf.name} has a through-hole label on a printed view edge",
                               hint="调整孔标注或视图位置，保留孔位和外形尺寸，复印核对引线横段与轮廓",
                               details={"through_hole_frame_checks": checks})
            if not review and any(row["status"] == "outside_frame" for row in checks):
                raise CadError(CHECKS_NOT_PASSED, f"{pdf.name} has a through-hole label outside the printed frame",
                               hint="调整零件图排版预留或孔标注位置，重新导出 PDF 核对实印内框",
                               details={"through_hole_frame_checks": checks})

    def _inspect_drawing_print_details(self, pdf: Path, label: str, tables, balloons, notes=(), hole_notes=(), *,
                                       floor_finishes=(), title_cells=(), title_metadata=(), review_content: bool = False,
                                       require_ai: bool = False) -> dict:
        evidence = {}
        if tables:
            evidence["bom_print_checks"] = self._inspect_bom_pdf(pdf, tables, label, review_content=review_content)
        if balloons:
            evidence["balloon_frame_print_checks"] = self._inspect_balloon_frames(
                pdf, balloons, label, review=review_content)
            if review_content:
                from ..balloon_layout import propose_balloon_moves

                for page in evidence["balloon_frame_print_checks"]:
                    if plan := propose_balloon_moves(page, evidence.get("bom_print_checks", ()), review_corner=True):
                        page["leader_move_proposal"] = plan
        if notes:
            try:
                evidence["technical_note_print_checks"] = verify_technical_note_print(pdf, notes, review_content=review_content)
            except TechnicalNotePrintError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}",
                               details={"technical_note_print_checks": exc.checks}) from exc
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} failed technical note print validation", hint=str(exc)) from exc
        if hole_notes:
            try:
                evidence["hole_note_print_checks"] = verify_hole_note_print(pdf, hole_notes, review_content=review_content)
            except HoleNotePrintError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}", details={"hole_note_print_checks": exc.checks}) from exc
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} failed hole note print validation", hint=str(exc)) from exc
        if floor_finishes:
            try:
                evidence["pocket_floor_finish_print_checks"] = verify_pocket_floor_finish_print(pdf, floor_finishes, review_content=review_content)
            except PocketFloorPrintError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}", details={"pocket_floor_finish_print_checks": exc.checks}) from exc
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} failed pocket floor finish validation", hint=str(exc)) from exc
        if title_cells:
            try:
                evidence["title_treatment_print_checks"] = verify_title_treatment_print(pdf, title_cells)
            except TitleTreatmentPrintError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}", details={"title_treatment_print_checks": exc.checks}) from exc
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} failed surface treatment print validation", hint=str(exc)) from exc
        if title_metadata or require_ai:
            try:
                evidence["title_metadata_print_checks"] = verify_title_metadata_print(
                    pdf, title_metadata, review_content=review_content, require_ai=require_ai)
            except TitleMetadataPrintError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}", details={"title_metadata_print_checks": exc.checks}) from exc
            except (OSError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"{label} failed title-block value print validation", hint=str(exc)) from exc
        return evidence

    def commit(self, revision: str, description: str = "", by: str = "", *, verify_assembly_bom: bool = False,
               step_models: list[str] | None = None, verify_drawing_views: bool = False,
               verify_drawing_freshness: bool = False, verify_drawing_tolerances: bool = False,
               verify_native_layout: bool = False, verify_drawing_dimensions: bool = False,
               flat_dxf_models: list[str] | None = None) -> dict[str, Any]:
        """发布：在图纸上填写版本和更改记录，然后校验并归档。"""
        from datetime import date as _date
        s = self._session()
        t = self._target(s.target_id)
        with t.lock:
            adapter = t.adapter
            from ..design import approval as design_approval

            # 试算件和签署已失效的设计项目件不能提交、发布
            design_approval.verify_specs(design_approval.service_root(self),
                                         [m.spec for m in self._models().values() if m.spec is not None],
                                         release=True)
            review_sources = source_summary(self._models())
            if review_sources and "source_reviews_clear" in s.policy.commit_requires:
                raise CadError(CHECKS_NOT_PASSED, "registered parts still require source review",
                               details={"source_review": review_sources})
            delivery = drawing_delivery(s, self._models(), revision)
            if delivery and not delivery["passed"] and s.policy.delivery_for(s.project):
                raise CadError(CHECKS_NOT_PASSED, "project drawing delivery schedule not satisfied",
                               details={"drawing_delivery": delivery})
            # The release manifest verifies dimensions for the entire set of registered drawings.
            verify_drawing_dimensions = verify_drawing_dimensions or any(
                isinstance(m.spec, DrawingSpec) and (m.spec.overall_plus_minus_mm or m.spec.overall_deviations_mm)
                for m in self._models().values())
            verify_native_layout = verify_native_layout or verify_drawing_dimensions
            if verify_assembly_bom and adapter.capabilities().get("bom.native", "none") == "none":
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native BOMs during release")
            if verify_drawing_views and not (adapter.delivers_drawing_pdf and adapter.supports_release_revision):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify printed views during release")
            if verify_drawing_freshness and not (adapter.delivers_drawing_pdf and adapter.supports_release_revision):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native drawing regeneration during release")
            if verify_native_layout and not (adapter.delivers_drawing_pdf and adapter.supports_release_revision
                                             and adapter.capabilities().get("drawing.native_layout", "none") != "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify saved native drawing layout during release")
            if verify_drawing_dimensions and not adapter.tracks_native_specs:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native drawing dimensions against registered specifications")
            if verify_drawing_tolerances and not (adapter.supports_release_revision
                                                  and adapter.capabilities().get("drawing.native_tolerances", "none") != "none"):
                raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot verify native drawing tolerances during release")
            if step_models:
                if not adapter.tracks_native_specs or adapter.capabilities().get("export.step", "none") == "none":
                    raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot deliver independently verified STEP files")
                if self.policy.step_validator_config is None:
                    raise CadError(CAPABILITY_UNSUPPORTED, "STEP reimport requires step_validator_config in the release policy")
                if len(step_models) != len(set(step_models)):
                    raise CadError(SPEC_INVALID, "step_models contains duplicate model names")
            if flat_dxf_models:
                if adapter.cad != "solidworks" or adapter.capabilities().get("export.dxf", "none") == "none":
                    raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot publish verified sheet-metal DXFs")
                if len(flat_dxf_models) != len(set(flat_dxf_models)):
                    raise CadError(SPEC_INVALID, "flat_dxf_models contains duplicate model names")
            native_edits = s.verified_native_edits.copy()
            for relative, record in native_edits.items():
                self._validate_saved_native_edit(adapter, s.work / relative, record)
            hist_file = s.release_root / s.project / "revisions.json"
            history = json.loads(hist_file.read_text(encoding="utf-8")) if hist_file.exists() else []
            previous = s.history_root / s.project / "revisions.json" if s.history_root else hist_file
            if previous != hist_file and s.base_delivery is None:  # 续版换了输出目录：版本记录从上一版接续
                carried = json.loads(previous.read_text(encoding="utf-8")) if previous.exists() else []
                if history != carried[:len(history)]:
                    raise CadError(CHECKS_NOT_PASSED, f"两处版本记录对不上：{hist_file} 与 {previous}",
                                   hint="续版时沿用上一版的 output_dir")
                history = carried
            if s.base_delivery is not None:
                received_history = s.received_revision_history
                local_base = hist_file.parent / s.base_revision
                local_manifest = local_base / "change_report.json"
                if (history != received_history[:len(history)] or (local_base.exists() and (
                        not local_manifest.is_file() or _sha256(local_manifest) != s.base_delivery["archive_manifest_sha256"]))):
                    raise CadError(CHECKS_NOT_PASSED, "local revision history or base archive conflicts with the received delivery")
                history = received_history
            if any(h["rev"].casefold() == revision.casefold() for h in history):
                raise CadError(POLICY_DENIED, f"revision {revision} already released", hint="使用新的修订号")
            mounting_proofs = {}
            insert_proofs = {}
            for m in self._models().values():
                if m.kind != "drawing":
                    m.require_current()
                if t.adapter.supports_release_revision:
                    latest = t.adapter.current_document(m.file)
                    if latest is None:
                        raise CadError(DOC_NOT_FOUND, f"working native file is missing for {m.name}")
                    m.file = latest
                if m.kind == "assembly" and m.spec.mounting_sites:
                    mounting_proofs[m.name] = self._require_sites(s, adapter, self._models(), m, "mounting")
                if m.kind == "assembly" and m.spec.insert_sites:
                    insert_proofs[m.name] = self._require_sites(s, adapter, self._models(), m, "insert")
            coverage = self._project_mounting_checks(s, adapter)
            if failed := [name for name, row in coverage.items() if not row["passed"]]:
                raise CadError(CHECKS_NOT_PASSED, f"independent mounting coverage failed for {', '.join(failed)}",
                               details={"mounting_coverage": coverage})
            changed = sorted(n for n, m in self._models().items() if m.kind != "drawing")
            # 须在盖版本号之前核对：签署绑定的是盖章前的内容
            interference_state = release_gates.interference_state(self, s, adapter)
            if release_gates.GATE in s.policy.commit_requires:
                release_gates.require_interference(interference_state)
            listed = release_gates.shipped(self, s, adapter)  # 在核对签署前取清单，之后的任何变化都拦下
            listed_external = release_gates.external_files(s, adapter)
            drawing_signoff = release_gates.signoff(self, s, adapter, interference_state)
            release_gates.require_platform_files(s)
            signed = drawing_signoff["status"] == "signed"
            # 调用方的文字（更改说明、更改人、编辑说明）没有人签过，不进图纸，只进清单；批准栏只写签署人
            approver = "、".join(dict.fromkeys(row["by"] for row in drawing_signoff["signatures"])) if signed else ""
            printed = "首次发布" if not history else "更改：" + "、".join(changed) if changed else "版本发布"
            if signed:  # 签审包里给签署人看过的更改说明才印到图上
                printed = "；".join(dict.fromkeys(
                    row["change_note"] for row in drawing_signoff["signatures"] if row["change_note"])) or printed
            said = description or "；".join(e["description"] for e in s.edits) or printed
            entry = {"rev": revision, "date": _date.today().isoformat(), "description": printed, "by": approver}
            revision_history = [*history, entry]
            try:
                validate_revision_history(revision_history, revision)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
            stamps, rebuilt = [], []
            for m in list(self._models().values()):
                if m.kind != "drawing":
                    continue
                tb = dict(m.spec.title_block)
                tb["revision"] = revision
                if by and not signed and not tb.get("designer"):
                    tb["designer"] = by
                spec = m.spec.model_copy(update={"title_block": tb, "revisions": revision_history})
                if t.adapter.supports_release_revision:
                    m.require_current()
                    title = {**m.resolved.title_block, **tb}
                    plan = replace(m.resolved, title_block=title, revisions=spec.revisions)
                    stamps.append((m.file.relative_to(s.work), m.name, spec, plan))
                else:
                    self._build(spec, cascade=False)
                    rebuilt.append(m.name)
            listed = release_gates.after_rebuild(self, s, adapter, listed, rebuilt)
            if verify_drawing_views and not stamps:
                raise CadError(CHECKS_NOT_PASSED, "printed view verification requires registered project drawings")
            if verify_native_layout and not stamps:
                raise CadError(CHECKS_NOT_PASSED, "native layout verification requires registered project drawings")
            gates = self._gates(delivery=delivery)
            if coverage:
                gates["mounting_coverage"] = True
            models = self._models()
            published = {m.name: m.file.relative_to(s.work).as_posix() for m in models.values()}
            native_models = self._continued_native_models(s, adapter)
            tracks_specs = adapter.tracks_native_specs
            master_hashes = {m.name: _sha256(m.file) for m in models.values() if m.kind != "drawing"} if tracks_specs else {}
            native_only = sorted(native_models.keys() | {m.name for m in models.values() if tracks_specs and (
                m.edited_outside_spec or (m.name in master_hashes and master_hashes[m.name] != m.spec_basis_sha256))})
            for name in flat_dxf_models or ():
                model = models.get(name)
                if model is None or not isinstance(model.spec, PartSpec) or model.spec.base.type != "sheet_metal" or name in native_only:
                    raise CadError(CHECKS_NOT_PASSED, f"flat-pattern DXF requires a current registered sheet-metal specification for {name}")
            length_checks = {}
            if verify_drawing_dimensions:
                dependencies = {name: model.deps for name, model in models.items()}
                for _, name, spec, plan in stamps:
                    names = {name} | self._reference_closure(name, dependencies)
                    if names.intersection(native_only):
                        raise CadError(CHECKS_NOT_PASSED, f"dimension verification needs current registered specifications for {name}")
                    lengths = planned_drawing_lengths(plan)
                    if not lengths:
                        raise CadError(CHECKS_NOT_PASSED, f"{name} has no planned overall dimensions or shaft segment lengths")
                    length_checks[name] = (plan, names, lengths)
            tolerance_plans = {}
            if verify_drawing_tolerances:
                for _, name, spec, plan in stamps:
                    if spec is not None:
                        frames = planned_tolerance_frames(plan)
                        datum_labels = [dimension.text for dimension in plan.dims if dimension.kind == "datum"]
                        finishes = planned_surface_finishes(plan, include_general=adapter.supports_general_surface_finish)
                        if not (frames or datum_labels or finishes):
                            continue
                        if name in native_only or spec.model in native_only:
                            raise CadError(CHECKS_NOT_PASSED, f"tolerance verification needs current registered specifications for {name}")
                        tolerance_plans[name] = (spec.model, frames, datum_labels, finishes)
                if not tolerance_plans:
                    raise CadError(CHECKS_NOT_PASSED, "native tolerance verification requires registered precision annotations")
            step_plans = {}
            step_validator = None
            if step_models:
                from ..step_delivery import load_step_validator, spec_step_reference

                reusable = {name: model.resolved for name, model in models.items() if model.kind != "drawing" and name not in native_only}
                for name in step_models:
                    if name not in reusable:
                        raise CadError(CHECKS_NOT_PASSED, f"STEP verification needs a current registered part or assembly specification for {name}")
                    step_plans[name] = spec_step_reference(name, reusable)
                step_validator = load_step_validator(self.policy.step_validator_config)
            spec_reuse = {"specs_reusable": bool(published) and not native_only,
                          "native_only_models": native_only} if tracks_specs else {}
            published_pdfs = {}
            printed_views = {}
            native_print_views = {}
            revised_print_layouts = {name: models[name].extra["native_print_layout"] for _, name, _, _ in stamps
                                     if "native_print_layout" in models[name].extra}
            native_pdfs = {}
            registered_documents = {adapter.document_key(s.work / rel) for rel in published.values()}
            refreshed_drawings = {key: row for key, row in self._native_pdf_receipts(s, adapter).items()
                                  if key not in registered_documents} if adapter.delivers_drawing_pdf else {}
            imported_drawings = []
            if verify_drawing_freshness:
                imported = {adapter.document_key(s.work / relative) for relative in s.source_paths}
                pending = imported - registered_documents - refreshed_drawings.keys()
                imported_drawings = [path for path in adapter.native_documents(s.work, ("drawing",))
                                     if adapter.document_key(path) in pending]
            native_stamps = {}
            for name, row in native_models.items():
                relative = Path(row["file"])
                source = s.work / relative
                key = adapter.document_key(source)
                if key in registered_documents or adapter.current_document(source) != source:
                    raise CadError(CHECKS_NOT_PASSED, f"working native continuation file is invalid for {name}")
                if row["kind"] == "drawing":
                    receipt = refreshed_drawings.get(key)
                    if not adapter.supports_release_revision or not receipt or receipt["file"] != relative.as_posix():
                        raise CadError(CHECKS_NOT_PASSED, f"native drawing {name} lacks a current PDF verification for release")
                    inspection = receipt["pdf_inspection"]
                    sheet_size = tuple(inspection["native_sheet_sizes_mm"][0] or inspection["sheets"][0]["size_mm"])
                    pdf_name = Path(adapter.document_version(relative.name)[0]).stem
                    plan = DrawingRevisionPlan(pdf_name, sheet_size, {"revision": revision, "designer": "" if signed else by}, revision_history)
                    stamps.append((relative, name, None, plan))
            if verify_drawing_freshness and not (stamps or refreshed_drawings or imported_drawings):
                raise CadError(CHECKS_NOT_PASSED, "drawing freshness verification requires at least one native drawing PDF")
            # 更改说明和更改人在发布时填写、写进图纸更改记录，不在图纸签署范围内
            notices = {"unsigned_description": dict(text=said, by=by, note="未经签署的说明")}
            warnings = list(s.policy.notices)
            if unchecked := [r["name"] for r in interference_state.values() if r["status"] == "unchecked"]:
                errors = [f"{r['name']} {r['reason']}" for r in interference_state.values()
                          if r["status"] == "unchecked" and r.get("reason", "").startswith("干涉检查报错")]
                warnings.insert(0, f"干涉未检查，须人工确认：{'、'.join(unchecked)}" + ("；" + "；".join(errors) if errors else ""))
            if failed := [r["name"] for r in interference_state.values() if not r["passed"]]:
                warnings.insert(0, f"干涉门已关闭，以下装配未通过检查仍然发布：{'、'.join(failed)}")
            if warnings:
                notices = {"release_warnings": warnings, **notices}
            report = {**notices, "models": [m.brief() for m in models.values()],
                      **({"source_review": review_sources} if review_sources else {}),
                      "edits": [{k: v for k, v in e.items() if k != "checkpoint"} for e in s.edits],
                      "published_files": published,
                      **({"drawing_delivery": delivery} if delivery else {}),
                      **({"working_mounting_checks": mounting_proofs} if mounting_proofs else {}),
                      **({"working_mounting_coverage": coverage} if coverage else {}),
                      **({"working_insert_checks": insert_proofs} if insert_proofs else {}),
                      "revision_history": revision_history,
                      **({"interference_checks": list(interference_state.values())} if interference_state else {}),
                      "drawing_signoff": drawing_signoff,
                      **({"foreign_files": carried} if (carried := sorted({release_gates.logical_name(adapter, rel)
                          for rel in s.delivered if adapter.current_document(s.work / rel) is not None})) else {}),
                      **({"base_delivery": s.base_delivery} if s.base_delivery is not None else {}),
                      **({"native_models": native_models} if native_models else {}),
                      **spec_reuse,
                      "placeholders": {name: path.relative_to(s.work).as_posix() for name, file in s.placeholders.items()
                                       if (path := t.adapter.current_document(file)) is not None}}
            if reviews := {m.name: rows for m in models.values() if isinstance(m.spec, DrawingSpec)
                           and (rows := general_tolerances.review(m.spec))}:
                report["general_tolerance_reviews"] = reviews
            if adapter.delivers_drawing_pdf and any(spec is not None for _, _, spec, _ in stamps):
                report["published_pdfs"] = published_pdfs
            if refreshed_drawings or imported_drawings:
                report["native_drawing_pdfs"] = native_pdfs
            external_before_stamping = None
            published_external = None
            work_length_sources = {}
            work_print_sources = {}
            work_imported_sources = {}

            def external_dependencies(records, staged, release):
                if not adapter.tracks_external_references:
                    return None
                direct = {Path(path).resolve() for row in records.values() for path in row["external"]}
                return self._capture_external_snapshot(adapter, direct, *s.private_roots, staged, release)

            def prepare_native(staged: Path, release: Path):
                if not stamps:
                    return t.adapter.prepare_release(staged, s.work, release, s.source_paths)
                work_digests = {relative: _sha256(s.work / relative) for relative, *_ in stamps}
                for relative, digest in work_digests.items():
                    if _sha256(staged / relative) != digest:
                        raise CadError(NATIVE_ERROR, f"working drawing changed while copying {relative} for release")
                stamped = {}

                def stamp(records):
                    nonlocal external_before_stamping
                    external_before_stamping = external_dependencies(records, staged, release)
                    if external_before_stamping is not None:
                        adapter.require_cold_external_references(set(external_before_stamping.digests))
                    for relative, name, spec, plan in stamps:
                        record = records.get(relative.as_posix())
                        if record is None:
                            raise CadError(NATIVE_ERROR, f"release references were not verified for {relative}")
                        references = {(staged / item).resolve() for item in record["internal"]}
                        references.update(Path(item).resolve() for item in record["external"])
                        draft = staged / relative
                        if t.adapter.delivers_drawing_pdf:
                            (draft.parent / f"{plan.name}.pdf").unlink(missing_ok=True)
                        written = (t.adapter.stamp_release_drawing(draft, plan, references) or draft).resolve()
                        if (not written.is_relative_to(staged.resolve()) or adapter.document_key(written) != adapter.document_key(draft)
                                or adapter.current_document(draft) != written):
                            raise CadError(NATIVE_ERROR, f"unexpected stamped native file {written} for {relative}")
                        stamped[relative] = written.relative_to(staged.resolve()).as_posix()
                        if spec is None:
                            native_models[name]["file"] = stamped[relative]
                            native_stamps[relative.as_posix()] = stamped[relative]
                        else:
                            published[name] = stamped[relative]
                            _write_spec(staged / f"{name}.spec.json", spec)
                    self._verify_external_snapshot(external_before_stamping)

                records = t.adapter.prepare_release_with_stamps(staged, s.work, release, s.source_paths, stamp)
                for relative, name, spec, plan in stamps:
                    work_digest = work_digests[relative]
                    if _sha256(s.work / relative) != work_digest:
                        raise CadError(NATIVE_ERROR, f"working drawing changed while stamping {relative}")
                    actual = stamped[relative]
                    if actual not in records:
                        raise CadError(NATIVE_ERROR, f"release references were not verified for {actual}")
                    records[actual].update(revision_stamped=revision, work_sha256=work_digest,
                                           sha256=_sha256(staged / actual))
                    if t.adapter.delivers_drawing_pdf:
                        pdf = (staged / actual).parent / f"{plan.name}.pdf"
                        if not has_pdf_signature(pdf):
                            raise CadError(NATIVE_ERROR, f"CAD did not produce a released PDF for {name}")
                        if spec is not None:
                            if verify_drawing_views or name not in revised_print_layouts:
                                views = drawing_print_views(plan, check_broken_tube=adapter.cad == "solidworks") if verify_drawing_views else None
                                if any("native_iso_scale" in view or "native_side_scale" in view for view in views or ()):
                                    saved = staged / actual
                                    sources = {staged / child for child in records[actual]["internal"]}
                                    sources.update(Path(child) for child in records[actual]["external"])
                                    try:
                                        native_views = adapter.read_released_isometric_views(saved, sources)
                                        views = bind_saved_print_views(views, native_views)
                                    except ValueError as exc:
                                        raise CadError(CHECKS_NOT_PASSED, f"released PDF for {name} failed native view readback",
                                                       hint=str(exc)) from exc
                                inspection = self._inspect_pdf(pdf, plan.sheet_size, f"released PDF for {name}", views=views)
                                if adapter.cad == "solidworks":
                                    self._check_hole_frame(pdf, plan, inspection)
                                inspection["planned_projection"] = spec.projection
                                records[actual]["drawing_pdf_inspection"] = inspection
                                if verify_drawing_views:
                                    printed_views[name] = [view["view"] for view in inspection["printed_views"]]
                            filename = pdf.relative_to(staged).as_posix()
                            records[actual]["drawing_pdf"] = {"file": filename, "sha256": _sha256(pdf)}
                            published_pdfs[name] = filename
                return records

            def verify_specs(root: Path, specs) -> None:
                for name, spec in specs.items():
                    path = root / f"{name}.spec.json"
                    try:
                        saved = type(spec).model_validate_json(path.read_bytes())
                        matches = saved == spec and (not isinstance(spec, DrawingSpec)
                                                     or ("views" in saved.model_fields_set) == ("views" in spec.model_fields_set))
                    except (ValueError, OSError):
                        matches = False
                    if not matches:
                        raise CadError(CHECKS_NOT_PASSED, f"{path.name} differs from the registered specification",
                                       hint="通过 cad_build_* 登记新的规格后再发布")

            def verify_native_pdfs(staged: Path):
                pairs = []
                for row in refreshed_drawings.values():
                    relative = row["file"]
                    drawing = s.work / relative
                    pdf = Path(row["exports"][0]).relative_to(s.work)
                    inspection = row["pdf_inspection"]
                    inputs = row["pdf_native_sha256"]
                    for filename, expected in {**inputs, pdf.as_posix(): inspection["sha256"]}.items():
                        working, copied = s.work / filename, staged / filename
                        if (not working.is_file() or not copied.is_file()
                                or _sha256(working) != expected or _sha256(copied) != expected
                                or (filename in inputs and (adapter.current_document(working) != working
                                                           or adapter.current_document(copied) != copied))):
                            raise CadError(CHECKS_NOT_PASSED, f"{filename} changed after validating the PDF for {relative}",
                                           hint="重新执行 cad_edit_existing 刷新工程图和配套 PDF 后再发布")
                    if pdf != drawing.relative_to(s.work).with_name(f"{Path(adapter.document_version(drawing.name)[0]).stem}.pdf"):
                        raise CadError(CHECKS_NOT_PASSED, f"invalid companion PDF for {relative}")
                    pairs.append((relative, pdf, inspection, inputs, row.get("pdf_external_sha256", {})))
                return pairs

            def prepare(staged: Path, release: Path):
                nonlocal published_external
                from .bound_calculations import verify_release_calculations

                verify_release_calculations(staged, models)
                specs = {name: m.spec for name, m in models.items()} if tracks_specs else {}
                verify_specs(staged, specs)
                if delivery and s.policy.delivery_for(s.project):
                    for relative, digest in delivery["file_sha256"].items():
                        copied = staged / relative
                        if not copied.is_file() or _sha256(copied) != digest:
                            raise CadError(CHECKS_NOT_PASSED, f"{relative} changed after checking the drawing schedule")
                # Include file: parts, which are not covered by registered model hashes.
                for kind, proofs in (("mounting", mounting_proofs), ("insert", insert_proofs),
                                     ("independent mounting", coverage)):
                    for name, proof in proofs.items():
                        for relative, digest in proof["native_sha256"].items():
                            if _sha256(staged / relative) != digest:
                                raise CadError(CHECKS_NOT_PASSED, f"{relative} changed after {kind} verification for {name}")
                for name, digest in master_hashes.items():
                    if _sha256(staged / published[name]) != digest:
                        raise CadError(CHECKS_NOT_PASSED, f"working native model changed while copying {name} for release")
                for name, (plan, _, _) in length_checks.items():
                    model = models[name]
                    inputs = self._prepare_native_readback(s, adapter, model.file)
                    if inputs.references[model.file] != {models[plan.model].file}:
                        raise CadError(CHECKS_NOT_PASSED, f"{name} does not reference its registered working model")
                    proof = self._verify_working_drawing_lengths(s, adapter, model, inputs, require_bindings=True)
                    for filename, digest in inputs.native_sha256.items():
                        if _sha256(staged / filename) != digest:
                            raise CadError(CHECKS_NOT_PASSED, f"{filename} changed while copying the measured inputs for {name}")
                    work_length_sources[name] = (inputs, proof)
                for name, baseline in revised_print_layouts.items():
                    model = models[name]
                    inputs = self._prepare_native_readback(s, adapter, model.file)
                    direct = inputs.references[model.file]
                    try:
                        if direct != {models[model.spec.model].file}:
                            raise ValueError("working drawing does not reference its registered model")
                        layout = adapter.read_published_drawing_layout(model.file, direct)
                        verify_native_drawing_layout(layout, model.resolved.sheet_size, model.spec.projection)
                        revised_native_print_views(baseline, layout)
                        if any(_sha256(staged / file) != digest for file, digest in inputs.native_sha256.items()):
                            raise ValueError("copied drawing inputs differ from the measured working files")
                    except (OSError, ValueError, TypeError, AttributeError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"working native print layout verification failed for {name}", hint=str(exc)) from exc
                    self._verify_working_native_inputs(adapter, inputs, f"measuring the working views of {name}", session=s)
                    work_print_sources[name] = (inputs, layout)
                for relative, proof in native_edits.items():
                    self._validate_saved_native_edit(adapter, staged / relative, proof)
                pairs = verify_native_pdfs(staged)
                for drawing in imported_drawings:
                    relative = drawing.relative_to(s.work).as_posix()
                    filename = Path(adapter.document_version(drawing.name)[0]).with_suffix(".pdf").name
                    pdf = Path(relative).with_name(filename)
                    review = {}
                    inputs = self._review_existing_drawing(s, adapter, drawing, staged / pdf, review)
                    for check in ("native", "pdf"):
                        result = review.get(check, {})
                        if result.get("status") != "verified":
                            raise CadError(CHECKS_NOT_PASSED, f"imported drawing could not be verified for release: {relative}",
                                           details=result.get("error"))
                    assert inputs is not None
                    for file, digest in inputs.native_sha256.items():
                        if _sha256(staged / file) != digest:
                            raise CadError(CHECKS_NOT_PASSED, f"{file} changed while copying inputs for {relative}")
                    work_imported_sources[relative] = inputs
                    external_inputs = {str(path): digest for path, digest in inputs.external.digests.items()}
                    pairs.append((relative, pdf, review["pdf"], inputs.native_sha256, external_inputs))
                records = prepare_native(staged, release)
                if native_edits:
                    archived_edits = report["verified_native_edits"] = {}
                    for relative, proof in native_edits.items():
                        saved = staged / relative
                        if adapter.current_document(saved) != saved:
                            raise CadError(CHECKS_NOT_PASSED, f"release preparation changed the verified iteration of {relative}")
                        work_digest, digest = proof["sha256"], _sha256(saved)
                        record = records.get(relative, {})
                        if digest != work_digest and (record.get("work_sha256"), record.get("sha256")) != (work_digest, digest):
                            raise CadError(CHECKS_NOT_PASSED, f"release preparation changed verified native edit {relative}")
                        archived_edits[relative] = {**proof, "work_sha256": work_digest, "sha256": digest}
                published_external = external_dependencies(records, staged, release)
                if external_before_stamping is not None and external_before_stamping != published_external:
                    raise CadError(CHECKS_NOT_PASSED, "external native references changed during release stamping")
                if published_external is not None:
                    report.update(published_external.manifest())
                references = {rel: set(record["internal"]) for rel, record in records.items()} if pairs else {}
                for relative, pdf, previous, inputs, external_inputs in pairs:
                    packaged_relative = native_stamps.get(relative, relative)
                    packaged_inputs = (inputs.keys() - {relative}) | {packaged_relative}
                    if packaged_relative not in records:
                        raise CadError(NATIVE_ERROR, f"release references were not verified for {packaged_relative}")
                    packaged = self._reference_closure(packaged_relative, references) | {packaged_relative}
                    if packaged != packaged_inputs:
                        raise CadError(CHECKS_NOT_PASSED, f"packaged native references differ from the PDF inputs for {relative}")
                    if published_external is not None:
                        direct = {Path(ref).resolve() for owner in packaged for ref in records.get(owner, {}).get("external", ())}
                        expected = {str(ref): published_external.digests[ref] for ref in published_external.reachable(direct)}
                        if expected != external_inputs:
                            raise CadError(CHECKS_NOT_PASSED, f"external native references differ from the PDF inputs for {relative}",
                                           hint="重新刷新工程图和配套 PDF 后发布")
                    copied = staged / pdf
                    digest = _sha256(copied)
                    if relative not in native_stamps and digest != previous["sha256"]:
                        raise CadError(CHECKS_NOT_PASSED, f"PDF for {relative} changed during release preparation")
                    record = records[packaged_relative]
                    record["drawing_pdf_inspection"] = self._inspect_native_pdf(
                        copied, previous["native_sheet_sizes_mm"], f"released PDF for {packaged_relative}")
                    if ordinate := previous.get("ordinate_print_checks"):
                        try:
                            record["drawing_pdf_inspection"]["ordinate_print_checks"] = verify_ordinate_print_replay(copied, ordinate)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, f"PDF for {packaged_relative} failed the archived ordinate print check",
                                           hint=str(exc)) from exc
                    record["drawing_pdf"] = {"file": pdf.as_posix(), "sha256": digest}
                    native_pdfs[packaged_relative] = pdf.as_posix()
                for name, digest in master_hashes.items():
                    source = models[name].file
                    if adapter.current_document(source) != source or _sha256(source) != digest:
                        raise CadError(CHECKS_NOT_PASSED, f"working native model changed while preparing release for {name}")
                verify_specs(s.work, specs)
                if tracks_specs:
                    verify_specs(staged, {**specs, **{name: spec for _, name, spec, _ in stamps if spec is not None}})
                self._verify_external_snapshot(published_external)
                return records

            def verify_drawing_sources(inputs, release, archived, refs, external):
                actual = {adapter.document_key(s.work / path.relative_to(release)): path for path in archived}
                expected = {adapter.document_key(s.work / relative): s.work / relative for relative in inputs.native_sha256}
                if actual.keys() != expected.keys() or len(actual) != len(archived) or len(expected) != len(inputs.native_sha256):
                    raise ValueError("archived drawing and working drawing use different native documents")
                relocated = {path: actual[key] for key, path in expected.items()}
                working_refs = {relocated.get(owner, owner): {relocated.get(child, child) for child in children}
                                for owner, children in inputs.references.items() if children}
                if working_refs != {owner: children for owner, children in refs.items() if children} or inputs.external.digests != external:
                    raise ValueError("archived drawing uses a different reference graph from its measured working drawing")

            def verify_installed(release, records, hashes):
                for relative, proof in native_edits.items():
                    self._validate_saved_native_edit(adapter, s.work / relative, proof)
                    installed = report["verified_native_edits"][relative]
                    self._validate_saved_native_edit(adapter, release / relative, installed)
                    self._verify_saved_datum_edit(adapter, release / relative, installed)
                if tolerance_plans:
                    self._verify_release_tolerance_frames(adapter, release, records, hashes, published_external, published, tolerance_plans)
                    report["verified_tolerance_drawings"] = sorted(published[name] for name in tolerance_plans)
                drawing_names = {published[name]: name for name in published_pdfs}
                with TemporaryDirectory(prefix=".cadmcp-release-pdf-", dir=release.parent) as folder:
                    for relative, record in records.items():
                        if "drawing_pdf" not in record:
                            continue
                        source = release / relative
                        try:
                            pdf, digest = verify_companion_pdf(release, relative, record, drawing_names.get(relative))
                            refs, inputs, outside = self._release_export_inputs(source, release, records, hashes, published_external)
                            self._verify_external_snapshot(published_external, outside)
                            output = Path(folder) / pdf.name
                            written = adapter.export_published(source, "pdf", output, release, refs)
                            if written.resolve() != output.resolve() or not has_pdf_signature(output):
                                raise ValueError("CAD did not write the expected comparison PDF")
                            ordinate = record.get("drawing_pdf_inspection", {}).get("ordinate_print_checks")
                            verified_ordinates = verify_ordinate_print_replay(output, ordinate) if ordinate else None
                            comparison = compare_drawing_pdf(pdf, output)
                        except (OSError, ValueError) as exc:
                            raise CadError(CHECKS_NOT_PASSED, f"PDF for {relative} differs from an export of its archived native drawing",
                                           hint=str(exc)) from exc
                        tables, balloons = adapter.read_drawing_bom_print_geometry(source, refs[source])
                        geometry = self._inspect_drawing_print_details(pdf, f"released PDF for {relative}", tables, balloons)
                        if adapter.cad == "solidworks" and relative in drawing_names:
                            pilot_targets = pilot_note_plan(models[drawing_names[relative]].resolved)
                            slot_targets = self._slot_targets(models[drawing_names[relative]].resolved, models)
                            if pilot_targets or slot_targets:
                                geometry.update(self._replay_released_pilots(
                                    adapter, source, refs.get(source, set()), pdf, pilot_targets, slot_targets))
                        if geometry:
                            self._verify_external_snapshot(published_external, outside)
                            if _sha256(pdf) != digest:
                                raise CadError(CHECKS_NOT_PASSED, f"released PDF changed while measuring drawing print geometry for {relative}")
                        if verify_drawing_freshness:
                            replay = Path(folder) / f"regenerated-{pdf.name}"
                            try:
                                written = adapter.export_regenerated_drawing(source, replay, refs)
                                if written.resolve() != replay.resolve() or not has_pdf_signature(replay):
                                    raise ValueError("CAD did not write the expected regenerated PDF")
                                if ordinate:
                                    verify_ordinate_print_replay(replay, ordinate)
                                regenerated = compare_drawing_pdf(pdf, replay)
                            except (OSError, ValueError) as exc:
                                raise CadError(CHECKS_NOT_PASSED, f"printed drawing changed after regeneration for {relative}",
                                               hint=str(exc)) from exc
                            record["drawing_regeneration_verification"] = {
                                **regenerated, "native_content_match": True, "archived_pdf_sha256": digest,
                                "native_sha256": {doc.relative_to(release).as_posix(): value for doc, value in sorted(inputs.items())},
                                "external_native_sha256": {str(ref): published_external.digests[ref] for ref in sorted(outside)}
                                if published_external is not None else {},
                            }
                            replay.unlink()
                        if any(not path.is_file() or _sha256(path) != expected for path, expected in inputs.items()):
                            raise CadError(CHECKS_NOT_PASSED, f"native release files changed while verifying PDF for {relative}")
                        name = drawing_names.get(relative)
                        if name in work_print_sources or (verify_native_layout and name is not None):
                            planned_size = list(models[name].resolved.sheet_size)
                            projection = models[name].spec.projection
                            adapter.require_cold_external_references(inputs.keys() | outside)
                            try:
                                layout = adapter.read_published_drawing_layout(source, refs[source])
                                verify_native_drawing_layout(layout, planned_size, projection)
                            except (OSError, ValueError, TypeError, AttributeError) as exc:
                                raise CadError(CHECKS_NOT_PASSED, f"native layout verification failed for {relative}", hint=str(exc)) from exc
                            if any(adapter.current_document(path) != path or _sha256(path) != expected for path, expected in inputs.items()):
                                raise CadError(CHECKS_NOT_PASSED, f"native release files changed while measuring views for {relative}")
                            layout_proof = {
                                **layout, "planned_size_mm": planned_size, "planned_projection": projection,
                                "native_sha256": {doc.relative_to(release).as_posix(): value for doc, value in sorted(inputs.items())},
                                "external_native_sha256": {str(ref): published_external.digests[ref] for ref in sorted(outside)}
                                if published_external is not None else {},
                            }
                            self._verify_external_snapshot(published_external, outside)
                            if verify_native_layout:
                                record["native_drawing_layout"] = layout_proof
                            if name in work_print_sources:
                                working_inputs, original = work_print_sources[name]
                                try:
                                    verify_drawing_sources(working_inputs, release, inputs, refs,
                                                           {ref: published_external.digests[ref] for ref in outside})
                                    regions = revised_native_print_views(original, layout, preserve_outlines=True)
                                except ValueError as exc:
                                    raise CadError(CHECKS_NOT_PASSED, f"archived native print layout differs for {relative}", hint=str(exc)) from exc
                                inspection = self._inspect_pdf(pdf, planned_size, f"archived PDF for {relative}", views=regions)
                                if adapter.cad == "solidworks" and name in models:
                                    self._check_hole_frame(pdf, models[name].resolved, inspection)
                                inspection["planned_projection"] = projection
                                inspection.update(geometry)
                                record.setdefault("drawing_pdf_inspection", inspection)
                                record["native_print_verification"] = {
                                    **layout_proof, "working_views": original["views"], "pdf_sha256": digest,
                                    "inspection": inspection,
                                }
                                native_print_views[name] = [view["view"] for view in inspection["printed_views"]]
                            if name in length_checks:
                                plan, required, lengths = length_checks[name]
                                direct = refs[source]
                                registered = {name for name, filename in published.items() if release / filename in inputs}
                                if required != registered or direct != {release / published[plan.model]}:
                                    raise CadError(CHECKS_NOT_PASSED, f"{relative} does not reference its registered release models")
                                native_hashes = record["native_drawing_layout"]["native_sha256"]
                                try:
                                    working_inputs, working_dimensions = work_length_sources[name]
                                    verify_drawing_sources(
                                        working_inputs, release, inputs, refs,
                                        {ref: published_external.digests[ref] for ref in outside} if published_external is not None else {})
                                    working = {"native_sha256": working_inputs.native_sha256, "measurements": working_dimensions["dimensions"]}
                                    native = adapter.read_cold_native(source, direct)
                                    dimensions = self._read_native_drawing_lengths(
                                        native, source, direct, layout, plan,
                                        models[name].extra.get("expects_overall_dimensions", False))
                                    dimensions = verify_drawing_length_bindings(
                                        lengths, working["measurements"], dimensions,
                                        match_targets=lambda changed: adapter.match_drawing_length_targets(source, direct, changed))
                                    dimension_proof = {"planned_lengths": lengths, "measurements": dimensions, "working": working}
                                    if working_holes := working_dimensions.get("hole_diameters"):
                                        archived_holes = verify_saved_hole_diameters(plan, native["dimensions"])
                                        dimension_proof["hole_diameters"] = {"working": working_holes, "archived": archived_holes}
                                    if working_floors := working_dimensions.get("section_floor_dimensions"):
                                        archived_floors = verify_saved_section_floors(plan, native.get("section_floor_dimensions", []))
                                        dimension_proof["section_floor_dimensions"] = {"working": working_floors, "archived": archived_floors}
                                    if working_grooves := working_dimensions.get("groove_width_dimensions"):
                                        archived_grooves = verify_saved_section_floors(plan, native.get("groove_width_dimensions", []), grooves=True)
                                        dimension_proof["groove_width_dimensions"] = {"working": working_grooves, "archived": archived_grooves}
                                    if working_distances := working_dimensions.get("edge_distances"):
                                        archived_distances = verify_saved_edge_distances(plan, native.get("edge_distances", []))
                                        dimension_proof["edge_distances"] = {"working": working_distances, "archived": archived_distances}
                                    if working_shaft := working_dimensions.get("shaft_diameter_tolerances"):
                                        archived_shaft = verify_saved_shaft_diameters(plan, native.get("shaft_diameter_tolerances", []))
                                        dimension_proof["shaft_diameter_tolerances"] = {"working": working_shaft, "archived": archived_shaft}
                                    if working_finishes := working_dimensions.get("pocket_floor_finishes"):
                                        archived_finishes = verify_saved_pocket_floor_finishes(plan, native.get("pocket_floor_finishes", []))
                                        dimension_proof["pocket_floor_finishes"] = {"working": working_finishes, "archived": archived_finishes}
                                    work_hashes = {file: records.get(file, {}).get("work_sha256", digest)
                                                   for file, digest in native_hashes.items()}
                                    verify_working_drawing_dimension_evidence(relative, dimension_proof, work_hashes)
                                except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
                                    raise CadError(CHECKS_NOT_PASSED, f"native dimension verification failed for {relative}", hint=str(exc)) from exc
                                if any(adapter.current_document(path) != path or _sha256(path) != expected
                                       for path, expected in inputs.items()):
                                    raise CadError(CHECKS_NOT_PASSED, f"native release files changed while measuring dimensions for {relative}")
                                self._verify_external_snapshot(published_external, outside)
                                record["drawing_dimension_verification"] = {
                                    **dimension_proof, "pdf_sha256": digest, "native_sha256": native_hashes,
                                    "external_native_sha256": record["native_drawing_layout"]["external_native_sha256"],
                                    "spec_sha256": {filename: _sha256(release / filename)
                                                    for filename in sorted(f"{model}.spec.json" for model in required)},
                                }
                        if geometry:
                            record["drawing_pdf_inspection"].update(geometry)
                        if adapter.cad == "solidworks" and name in models:
                            self._check_leaders(pdf, models[name].resolved, record["drawing_pdf_inspection"])
                        record["archived_pdf_verification"] = {**comparison, "archived_pdf_sha256": digest,
                                                               "native_drawing_sha256": inputs[source],
                                                               **({"ordinate_print_checks": verified_ordinates} if verified_ordinates else {})}
                        output.unlink()
                if verify_native_layout:
                    measured = {relative for relative, row in records.items() if "native_drawing_layout" in row}
                    if not measured or measured != drawing_names.keys():
                        raise CadError(CHECKS_NOT_PASSED, "could not measure every published native drawing layout")
                    report["verified_native_drawing_layouts"] = sorted(measured)
                if revised_print_layouts:
                    if native_print_views.keys() != revised_print_layouts.keys():
                        raise CadError(CHECKS_NOT_PASSED, "could not verify every revised native print in the release")
                    report["verified_native_print_drawings"] = sorted(published[name] for name in native_print_views)
                if verify_drawing_dimensions:
                    measured = {relative for relative, row in records.items() if "drawing_dimension_verification" in row}
                    if not measured or measured != {published[name] for name in length_checks}:
                        raise CadError(CHECKS_NOT_PASSED, "could not measure native dimensions in every registered release drawing")
                    report["verified_drawing_dimensions"] = sorted(measured)
                if verify_drawing_freshness:
                    regenerated_drawings = sorted(relative for relative, record in records.items() if "drawing_pdf" in record)
                    if not regenerated_drawings:
                        raise CadError(CHECKS_NOT_PASSED, "release has no native drawing PDFs to verify by regeneration")
                    report["regenerated_drawings"] = regenerated_drawings
                if verify_assembly_bom:
                    declared = {published[name]: published[model.spec.model] for name, model in models.items()
                                if model.kind == "drawing" and models[model.spec.model].kind == "assembly"}
                    report["assembly_bom_verifications"] = self._verify_release_assembly_boms(
                        adapter, release, records, hashes, published_external, declared)
                if step_plans:
                    report["verified_step_exports"] = self._deliver_release_steps(
                        adapter, step_validator, release, records, hashes, published_external, published, step_plans)
                if flat_dxf_models:
                    report["verified_flat_dxfs"] = self._deliver_release_flat_dxfs(
                        adapter, release, records, hashes, published_external, published, flat_dxf_models)
                for relative, proof in native_edits.items():
                    self._validate_saved_native_edit(adapter, s.work / relative, proof)
                for name, (inputs, _) in work_length_sources.items():
                    self._verify_working_native_inputs(adapter, inputs, f"publishing the measured drawing {name}", session=s)
                for name, (inputs, _) in work_print_sources.items():
                    self._verify_working_native_inputs(adapter, inputs, f"publishing the measured print of {name}", session=s)
                for relative, inputs in work_imported_sources.items():
                    self._verify_working_native_inputs(adapter, inputs, f"publishing the imported drawing {relative}", session=s)

            dest = s.commit(revision, gates, report,
                            prepare=prepare,
                            verify_external=lambda digests: release_gates.verify_external(listed_external, digests),
                            verify_copy=lambda staged: release_gates.verify_shipped(self, s, adapter, listed, staged),
                            native_documents=lambda staged: t.adapter.native_documents(staged, ("part", "assembly", "drawing")),
                            verify_installed=verify_installed if verify_assembly_bom or step_plans or native_edits or tolerance_plans
                            or flat_dxf_models or (adapter.delivers_drawing_pdf and (stamps or refreshed_drawings or imported_drawings)) else None)
            hist_file.write_text(json.dumps(revision_history, ensure_ascii=False, indent=1), encoding="utf-8")
            return {"ok": True, **notices, "release": str(dest), "gates": gates, "revision_entry": entry,
                    "drawing_signoff": {k: v for k, v in drawing_signoff.items() if k != "signatures"},
                    **({"interference": {r["name"]: r["status"] for r in interference_state.values()}}
                       if interference_state else {}),
                    **({"source_review": review_sources} if review_sources else {}),
                    "rewritten_references": sum(row["rewritten"] for row in s.release_references.values()),
                    "published_files": published,
                    **({"native_models": native_models} if native_models else {}),
                    **spec_reuse,
                    **({"external_native_sha256": report["external_native_sha256"]} if published_external and published_external.digests else {}),
                    **({"native_drawing_pdfs": native_pdfs} if native_pdfs else {}),
                    **({"published_pdfs": published_pdfs} if published_pdfs else {}),
                    **({"verified_drawing_views": printed_views} if verify_drawing_views else {}),
                    **({"verified_native_print_views": native_print_views} if native_print_views else {}),
                    **({"verified_native_drawing_layouts": report["verified_native_drawing_layouts"]} if verify_native_layout else {}),
                    **({"verified_drawing_dimensions": report["verified_drawing_dimensions"]} if verify_drawing_dimensions else {}),
                    **({"regenerated_drawings": report["regenerated_drawings"]} if verify_drawing_freshness else {}),
                    **({"verified_tolerance_drawings": report["verified_tolerance_drawings"]} if tolerance_plans else {}),
                    **({"published_boms": {name: proof["workbook"]["file"]
                                           for name, proof in report["assembly_bom_verifications"].items()}}
                       if verify_assembly_bom else {}),
                    **({"published_steps": {name: proof["step"]["file"] for name, proof in report["verified_step_exports"].items()}}
                       if step_plans else {}),
                    **({"published_flat_dxfs": {source: proof["file"] for source, proof in report["verified_flat_dxfs"].items()}}
                       if flat_dxf_models else {}),
                    **({"published_calculation_files": report["calculation_files"]} if report["calculation_files"] else {})}

    def build_frame(self, spec_dict: dict[str, Any]) -> dict[str, Any]:
        """型材机架：生成装配 spec 并建模，返回下料清单。"""
        from ..frame import FrameSpec, frame_assembly
        fs = FrameSpec.model_validate(spec_dict)
        if fs.construction == "welded":
            from ..frame import weld_frame_part
            part = weld_frame_part(fs)
            out = self.build(PartSpec.model_validate(part))
            out["cut_list"] = out["summary"]["cut_list"]
            out["total_profile_m"] = round(sum(r["length_mm"] * r["qty"] for r in out["cut_list"]
                                               if r["kind"] == "member") / 1000, 3)
            out["part_spec"] = part
            return out
        asm, cut = frame_assembly(fs, self.library)
        out = self.build(AssemblySpec.model_validate(asm))
        out["cut_list"] = cut
        out["total_profile_m"] = round(sum(c["length_mm"] * c["qty"] for c in cut) / 1000, 3)
        out["assembly_spec"] = asm
        return out

    def _calculation_report(self, kind, params, parameter_bindings):
        if parameter_bindings:
            try:
                calc_mod.bound_inputs(params, parameter_bindings, kind=kind)
            except ValueError as exc:
                raise CadError(SPEC_INVALID, str(exc)) from exc
        rep = calc_mod.run(kind, params)
        if parameter_bindings:
            rep["parameter_bindings"] = {field: binding.model_dump() for field, binding in parameter_bindings.items()}
        calc_mod.add_library_matches(rep, self.library)
        return rep

    def calc(self, kind: str, params: dict[str, Any], *,
             parameter_bindings: dict[str, calc_mod.CalculationParameterBinding] | None = None) -> dict[str, Any]:
        """选型计算；有变更会话时把计算书写入工作区（随发布一起归档）。"""
        rep = self._calculation_report(kind, params, parameter_bindings)
        sess = self.sessions.get(self.current) if self.current else None
        if sess is not None:
            with self._target(sess.target_id).lock:
                directory = sess.work / "calcs"
                if directory.resolve() != directory:
                    raise CadError(POLICY_DENIED, "工作区计算书目录已重定向")
                directory.mkdir(exist_ok=True)
                numbers = (path.name.partition("_")[0] for path in directory.iterdir())
                n = max((int(value) for value in numbers if value.isascii() and value.isdigit()), default=0) + 1
                base = directory / f"{n:02d}_{kind}"
                report = base.with_suffix(".md")
                with TemporaryDirectory(prefix=".calculation-", dir=directory) as folder:
                    staged = Path(folder)
                    markdown = staged / report.name
                    evidence = staged / base.with_suffix(".json").name
                    markdown.write_text(calc_mod.to_markdown(rep), encoding="utf-8")
                    evidence.write_text(json.dumps(rep, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf-8")
                    markdown.rename(report)
                    try:
                        evidence.rename(base.with_suffix(".json"))
                    except OSError:
                        report.unlink()
                        raise
                rep["report"] = str(report)
                sess.log("calc", {"kind": kind, "report": rep["report"]})
        return rep

    def search_library(self, query: str = "", category: str | None = None, *, include_archive: bool = False) -> dict[str, Any]:
        items = self.library.search(query, category)
        if self.learned is not None:
            items += self.learned.library_items(query, category, include_archive=include_archive)
        return {"ok": True, "items": sorted(items, key=lambda row: row.get("status") == "example")}  # 示例件排最后

    # ---------- 学习现有项目 ----------
    def _learned(self):
        if self.learned is None:
            raise CadError(SPEC_INVALID, "未配置学习结果目录", hint="node.yaml 设置 learn_dir，或先运行 cadmcp learn scan")
        return self.learned

    def get_conventions(self, category: str | None = None) -> dict[str, Any]:
        from ..drawing_info import DrawingInfo

        learned = self._learned()
        return {"ok": True, "status": learned.status(), "conventions": learned.conventions(category),
                "drawing_defaults": learned.drawing_defaults(),
                **({"drawing_info": asdict(DrawingInfo.load(self.drawing_info_file))} if self.drawing_info_file else {})}

    def check_seated_rotation(self, file, request):
        from ..learn.seated_rotation import inspect_seated_rotation

        try:
            data = self._step_snapshot(file, request.sha256)
            result = inspect_seated_rotation(data, request)
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read installed STEP") from exc
        except ImportError as exc:
            raise CadError(CAPABILITY_UNSUPPORTED, "seated rotation requires Open CASCADE") from exc
        except (ValueError, RuntimeError, ArithmeticError, KeyError, IndexError) as exc:
            raise CadError(SPEC_INVALID, f"seated rotation review failed: {exc}") from exc
        return dict(ok=True, **result)

    def compare_step_slots(self, before, after, before_sha256, after_sha256, frame_basis,
                           before_pdf=None, before_pdf_sha256=None, mount=None, shift_trial=None):
        import hashlib

        from ..learn.slot_revision import compare_slots
        from ..learn.step_shoulders import _LIMIT

        if not frame_basis.strip():
            raise CadError(SPEC_INVALID, "common coordinate frame basis required")
        inputs = []
        try:
            for file, digest in ((before, before_sha256), (after, after_sha256)):
                path = Path(file)
                if not path.is_absolute():
                    raise ValueError("absolute STEP path required")
                path = path.resolve()
                self.policy.check_read(path)
                if path.suffix.lower() not in {".step", ".stp"} or not path.is_file():
                    raise ValueError("expected a STEP part")
                with path.open("rb") as stream:
                    data = stream.read(_LIMIT+1)
                if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("STEP input exceeds size limit or SHA-256 mismatch")
                inputs.append(data)
            result = compare_slots(*inputs, mount=mount)
            if shift_trial is not None:
                from .slot_shift import trial

                if mount is None:
                    raise ValueError("shift_trial requires mount")
                result["shift_trial"] = trial(self, *inputs, result, mount, shift_trial)
            if before_pdf is not None or before_pdf_sha256 is not None:
                from ..learn.slot_revision import purchase_labels

                if not before_pdf or not before_pdf_sha256 or not Path(before_pdf).is_absolute():
                    raise ValueError("expected purchase PDF path and digest")
                pdf = Path(before_pdf).resolve()
                self.policy.check_read(pdf)
                if pdf.suffix.lower() != ".pdf" or not pdf.is_file():
                    raise ValueError("expected a purchase PDF")
                with pdf.open("rb") as stream:
                    data = stream.read(_LIMIT+1)
                if len(data) > _LIMIT or hashlib.sha256(data).hexdigest() != before_pdf_sha256:
                    raise ValueError("purchase PDF size or SHA-256 mismatch")
                result["before_pdf_sha256"] = before_pdf_sha256
                labels = purchase_labels(result["before"], data)
                result["before_labels"] = labels
                if labels["status"] != "candidate_match":
                    result["issues"].append("purchase_slot_labels_"+labels["status"])
            if shift_trial is not None and shift_trial.summary_only:
                from .slot_shift import summarize_trial

                result = summarize_trial(result)
        except (ValueError, RuntimeError, OSError, OverflowError) as exc:
            raise CadError(SPEC_INVALID, f"slot comparison failed: {exc}") from exc
        return dict(ok=True, frame_basis=frame_basis, before_sha256=before_sha256,
                    after_sha256=after_sha256, **result)

    def compare_step_plate_pdf(self, file: str, pdf: str, material: str, expected_sha256: str,
                               expected_pdf_sha256: str | None = None,
                               material_density_kg_m3: float | None = None,
                               additional_pairs: list[dict[str, str]] | None = None) -> dict[str, Any]:
        draft = self.draft_step_plate(file, "SourceReview", material, expected_sha256,
                                      material_density_kg_m3=material_density_kg_m3, pdf=pdf,
                                      expected_pdf_sha256=expected_pdf_sha256, additional_pairs=additional_pairs)
        return dict(ok=True, **draft["source_review"])

    def _plate_pair_paths(self, file, step_hash, pairs, *, recheck=False):
        from ..learn.step_shoulders import _LIMIT

        if len(pairs) > 8:
            raise CadError(SPEC_INVALID, "expected at most eight additional STEP/PDF pairs")
        for pair in pairs:
            if (not isinstance(pair, dict) or set(pair) != {"file", "pdf", "expected_pdf_sha256"}
                    or not all(isinstance(v, str) and v for v in pair.values())):
                raise CadError(SPEC_INVALID, "expected file, pdf and expected_pdf_sha256 for each additional pair")
            try:
                source, sheet = Path(pair["file"]), Path(pair["pdf"])
                if not source.is_absolute() or not sheet.is_absolute():
                    raise CadError(SPEC_INVALID, "expected absolute additional source paths")
                source, sheet = source.resolve(), sheet.resolve()
                self.policy.check_read(source)
                self.policy.check_read(sheet)
                if (source.suffix.lower() not in (".stp", ".step") or sheet.suffix.lower() != ".pdf"
                        or source.parent != sheet.parent or source.stem.casefold() != Path(file).stem.casefold()
                        or source.stem.casefold() != sheet.stem.casefold()):
                    raise CadError(SPEC_INVALID, "expected same-code additional STEP and companion PDF")
                for path, digest in ((source, step_hash), (sheet, pair["expected_pdf_sha256"].lower())):
                    if not path.is_file() or path.stat().st_size > _LIMIT:
                        raise CadError(SPEC_INVALID, "invalid or oversized additional source")
                    if (recheck or path == source) and _sha256(path) != digest:
                        raise CadError(CHECKS_NOT_PASSED, "additional source digest differs from reviewed source")
                yield str(source), str(sheet), pair["expected_pdf_sha256"]
            except OSError as exc:
                raise CadError(DOC_NOT_FOUND, "cannot read additional STEP or PDF") from exc

    def _compare_plate_pdf(self, file, pdf, draft, expected_pdf_sha256):
        import hashlib

        from ..learn.plate_pdf import compare_pdf

        if not Path(file).is_absolute() or not Path(pdf).is_absolute():
            raise CadError(SPEC_INVALID, "expected absolute STEP and PDF paths")
        try:
            source, sheet = Path(file).resolve(), Path(pdf).resolve()
            self.policy.check_read(source)
            self.policy.check_read(sheet)
            if (sheet.suffix.lower() != ".pdf" or source.parent != sheet.parent
                    or source.stem.casefold() != sheet.stem.casefold()):
                raise CadError(SPEC_INVALID, "expected a same-directory PDF with the same drawing code")
            limit = 24 * 1024**2
            with sheet.open("rb") as stream:
                data = stream.read(limit+1)
            if len(data) > limit:
                raise CadError(SPEC_INVALID, "companion PDF exceeds 24 MiB")
            if expected_pdf_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_pdf_sha256.lower():
                raise CadError(CHECKS_NOT_PASSED, "PDF digest differs from the reviewed source")
            result = compare_pdf(draft, source.stem, data)
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read drawing source") from exc
        except (ValueError, OverflowError) as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        return result

    def check_step_plate(self, file: str, name: str, expected_sha256: str,
                         pdf: str | None = None,
                         additional_pairs: list[dict[str, str]] | None = None) -> dict[str, Any]:
        from ..learn.plate_readback import check_saved_plate
        from ..register_review import restore_budget, radial_fields

        session = self._session()
        target = self._target(session.target_id)
        reader = getattr(target.adapter, "read_saved_plate", None)
        if not reader:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot reopen and measure saved plate faces")
        with target.lock:
            model = self._models().get(name)
            if not model or model.kind != "part" or not isinstance(model.spec, PartSpec):
                raise CadError(DOC_NOT_FOUND, "expected a registered part")
            path = self._work_file(str(model.file), session=session)
            digest = _sha256(path)
            if (model.needs_rebuild or model.edited_outside_spec or model.spec_basis_sha256 != digest
                    or model.regen.get("status") != "ok"):
                raise CadError(CHECKS_NOT_PASSED, "expected an unchanged, regenerated native part")
            props = model.spec.properties
            bound_pdf = props.get("CADMCP_PDF_SHA256")
            if "CADMCP_STEP_SHA256" in props and props["CADMCP_STEP_SHA256"] != expected_sha256.lower():
                raise CadError(CHECKS_NOT_PASSED, "STEP digest differs from the registered draft")
            if bound_pdf and (not pdf or "CADMCP_STEP_SHA256" not in props):
                raise CadError(CHECKS_NOT_PASSED, "provide the original STEP and companion PDF for this draft")
            try:
                budget = restore_budget(props)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, "invalid register budget evidence") from exc
            draft = self.draft_step_plate(file, name, model.spec.material, expected_sha256,
                                          register_budget=budget, pdf=pdf, expected_pdf_sha256=bound_pdf,
                                          additional_pairs=additional_pairs,
                                          material_density_kg_m3=model.spec.material_density_kg_m3)
            variants = draft.get("source_review", {}).get("variants", [])
            if alternate_pdfs(props) != [item["pdf_sha256"] for item in variants]:
                raise CadError(CHECKS_NOT_PASSED, "provide the registered additional source pairs")
            expected = resolve_part(PartSpec.model_validate(draft["part"]))
            self.drawing_pool.require_document_headroom(target.adapter)
            try:
                reading = reader(path)
                source = Path(file).resolve(strict=True)
                self.policy.check_read(source)
                if (reading["sha256"] != digest or _sha256(path) != digest or not reading["configuration"]
                        or _sha256(source) != draft["step_sha256"]):
                    raise CadError(CHECKS_NOT_PASSED, "native part or STEP source changed during verification")
                result = check_saved_plate(expected, reading)
                native = reading.get("register_properties", {})
                if budget is not None or radial_fields(native):
                    regenerated = draft["part"]["properties"]
                    keys = set(radial_fields(props)) | {"CADMCP_REVIEW", "CADMCP_STEP_SHA256", "CADMCP_NOTE_1"}
                    if bound_pdf:
                        keys.add("CADMCP_PDF_SHA256")
                    if (budget is None or radial_fields(native) != radial_fields(props)
                            or native.get("CADMCP_PDF_SHA256") != bound_pdf
                            or alternate_pdfs(native) != alternate_pdfs(props)
                            or any(not props.get(k) or native.get(k) != props[k] or regenerated.get(k) != props[k]
                                   for k in keys)):
                        raise CadError(CHECKS_NOT_PASSED, "saved register evidence differs from the reviewed draft")
                    result["register_clearance"] = draft["register_clearance"]
                result["sleeve_walls"] = draft["sleeve_walls"]
                if pdf is None and (draft["part"]["properties"]["CADMCP_REVIEW"] == "hold"
                                    or props.get("CADMCP_REVIEW") == "hold"):
                    result.update(geometry_status=result["status"], status="hold")
                    result["issues"].append("source_review_hold")
                if pdf is not None:
                    sheet = Path(pdf).resolve(strict=True)
                    self.policy.check_read(sheet)
                    review = draft["source_review"]
                    if _sha256(sheet) != review["pdf_sha256"]:
                        raise CadError(CHECKS_NOT_PASSED, "companion PDF changed during verification")
                    list(self._plate_pair_paths(file, draft["step_sha256"], additional_pairs or [], recheck=True))
                    result.update(geometry_status=result["status"], source_review=review)
                    if review["status"] == "hold" or props.get("CADMCP_REVIEW") == "hold":
                        result["status"] = "hold"
                        result["issues"].append("source_review_hold")
            except (KeyError, ValueError, OSError, TypeError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid plate evidence: {exc}") from exc
        return dict(result, ok=True, name=name, step_sha256=draft["step_sha256"], native_sha256=digest,
                    configuration=reading["configuration"], registration_status=draft["registration"]["status"],
                    source_from_part_mm=draft["source_from_part_mm"], findings=draft["findings"],
                    coaxial_surfaces=draft["coaxial_surfaces"], detached_surfaces=draft["detached_surfaces"])

    def check_mount_reversal(self, file, expected_sha256, request, probe_z_mm=None):
        from ..learn.mount_reversal import check_mount_reversal

        try:
            data = self._step_snapshot(file, expected_sha256)
            return dict(ok=True, **check_mount_reversal(data, request, probe_z_mm))
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read mounting STEP") from exc
        except ImportError as exc:
            raise CadError(CAPABILITY_UNSUPPORTED, "mounting differences require Open CASCADE") from exc
        except (ValueError, ArithmeticError, RuntimeError, KeyError, IndexError) as exc:
            raise CadError(SPEC_INVALID, f"invalid mounting comparison: {exc}") from exc

    def check_bore_growth(self, file, expected_sha256, part, group, indices, diameter_mm):
        from ..learn.bore_growth import trial_bore_growth

        try:
            data = self._step_snapshot(file, expected_sha256)
            _, result = trial_bore_growth(data, part, group, indices, diameter_mm)
            return dict(ok=True, **result)
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read bore STEP") from exc
        except ImportError as exc:
            raise CadError(CAPABILITY_UNSUPPORTED, "bore trial requires Open CASCADE") from exc
        except (ValueError, ArithmeticError, RuntimeError, KeyError, IndexError) as exc:
            raise CadError(SPEC_INVALID, f"invalid bore trial: {exc}") from exc

    def _step_snapshot(self, file, expected_sha256):
        import hashlib
        from ..learn.step_shoulders import _LIMIT

        path = Path(file)
        if not path.is_absolute() or path.suffix.lower() not in {".stp", ".step"}:
            raise CadError(SPEC_INVALID, "expected an absolute STEP file path")
        path = path.resolve()
        self.policy.check_read(path)
        if not path.is_file() or path.suffix.lower() not in {".stp", ".step"}:
            raise CadError(DOC_NOT_FOUND, "expected an existing STEP file")
        with path.open("rb") as f:
            data = f.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise CadError(SPEC_INVALID, "STEP exceeds size limit")
        if hashlib.sha256(data).hexdigest() != expected_sha256.lower():
            raise CadError(CHECKS_NOT_PASSED, "STEP digest differs from the reviewed source")
        return data

    def check_step_sections(self, file, expected_sha256, part, drawing, frame_left_mm, *, register_axes=False,
                            rebuilt_file=None, rebuilt_sha256=None):
        from ..learn.step_sections import check_step_sections

        if (rebuilt_file is None) != (rebuilt_sha256 is None):
            raise CadError(SPEC_INVALID, "rebuilt STEP path and SHA256 must be supplied together")
        try:
            data = self._step_snapshot(file, expected_sha256)
            rebuilt = self._step_snapshot(rebuilt_file, rebuilt_sha256) if rebuilt_file is not None else None
            return dict(ok=True, **check_step_sections(data, part, drawing, frame_left_mm,
                                                       register_axes=register_axes, rebuilt_data=rebuilt))
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read STEP file") from exc
        except ImportError as exc:
            raise CadError(CAPABILITY_UNSUPPORTED, "STEP section checks require Open CASCADE") from exc
        except (ValueError, ArithmeticError, RuntimeError, KeyError, IndexError) as exc:
            raise CadError(SPEC_INVALID, f"invalid STEP section geometry: {exc}") from exc

    def extract_step_counterbores(self, file: str, expected_sha256: str | None = None):
        from ..learn.step_counterbores import extract_counterbores

        path = Path(file)
        if not path.is_absolute() or path.suffix.lower() not in {".stp", ".step"}:
            raise CadError(SPEC_INVALID, "expected an absolute STEP file path")
        try:
            path = path.resolve()
            self.policy.check_read(path)
            if not path.is_file() or path.suffix.lower() not in {".stp", ".step"}:
                raise CadError(DOC_NOT_FOUND, "expected an existing STEP file")
            result = extract_counterbores(path)
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read STEP file") from exc
        except (ValueError, OverflowError, KeyError, IndexError) as exc:
            raise CadError(SPEC_INVALID, f"invalid STEP hole geometry: {exc}") from exc
        if expected_sha256 is not None and result["step_sha256"] != expected_sha256.lower():
            raise CadError(CHECKS_NOT_PASSED, "STEP digest differs from the reviewed source")
        return dict(ok=True, **result)

    def draft_step_plate(self, file: str, name: str, material: str,
                         expected_sha256: str | None = None, *, pdf: str | None = None,
                         expected_pdf_sha256: str | None = None,
                         material_density_kg_m3: float | None = None,
                         additional_pairs: list[dict[str, str]] | None = None,
                         register_budget=None, reference_layout: PartSpec | None = None, thread_trial=False,
                         edge_trial_allowance_mm: float | None = None) -> dict[str, Any]:
        from ..learn.plate_pdf import bind_review, compare_variants
        from ..register_budget import register_budget as screen_register
        from ..learn.step_plate import draft_plate

        if edge_trial_allowance_mm is not None:
            import math

            if (not thread_trial or isinstance(edge_trial_allowance_mm, bool)
                    or not math.isfinite(edge_trial_allowance_mm) or edge_trial_allowance_mm < 0):
                raise CadError(SPEC_INVALID, "edge allowance requires thread_trial and a finite non-negative value")
        if thread_trial and not (expected_sha256 and pdf and expected_pdf_sha256):
            raise CadError(SPEC_INVALID, "thread trial requires STEP and PDF digests")
        if (expected_pdf_sha256 is not None or additional_pairs) and pdf is None:
            raise CadError(SPEC_INVALID, "expected a companion PDF path with its digest")

        path = Path(file)
        if not path.is_absolute() or path.suffix.lower() not in {".stp", ".step"}:
            raise CadError(SPEC_INVALID, "expected an absolute STEP file path")
        try:
            path = path.resolve()
            self.policy.check_read(path)
            if not path.is_file() or path.suffix.lower() not in {".stp", ".step"}:
                raise CadError(DOC_NOT_FOUND, "expected an existing STEP file")
            result = draft_plate(path, name=name, material=material, material_density_kg_m3=material_density_kg_m3)
        except OSError as exc:
            raise CadError(DOC_NOT_FOUND, "cannot read STEP file") from exc
        except (ValueError, OverflowError) as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        if expected_sha256 is not None and result["step_sha256"] != expected_sha256.lower():
            raise CadError(CHECKS_NOT_PASSED, "STEP digest differs from the reviewed source")
        if pdf is not None:
            primary = self._compare_plate_pdf(str(path), pdf, result, expected_pdf_sha256)
            copies = [self._compare_plate_pdf(src, sheet, result, digest)
                      for src, sheet, digest in self._plate_pair_paths(path, result["step_sha256"], additional_pairs or [])]
            bind_review(result, compare_variants(primary, copies))
        from ..adapters.solidworks.plate_drawing_check import check_plate_drawing

        try:
            clearance = screen_register(result, register_budget)
        except ValueError as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        if clearance is not None:
            result["register_clearance"] = clearance
            if register_budget is not None:
                from ..register_review import bind_budget

                bind_budget(result, clearance)
        if reference_layout is not None:
            from ..plate_layout import compare_plate_layout

            try:
                measured = resolve_part(PartSpec.model_validate(result["part"]))
                reference = resolve_part(reference_layout)
                layout = compare_plate_layout(reference, measured)
            except ValueError as exc:
                raise CadError(SPEC_INVALID, str(exc)) from exc
            import hashlib

            digest = hashlib.sha256(reference_layout.model_dump_json().encode("utf8")).hexdigest()
            result["layout_check"] = dict(layout, reference_sha256=digest)
            props = result["part"]["properties"]
            props["CADMCP_LAYOUT_SHA256"] = digest
            review = result.get("source_review", {})
            issues = []
            if review.get("title_code_evidence") == "a4_title_cells":
                from ..learn.purchase_plate import reference_checks

                checks = reference_checks(reference, review)
                result["layout_check"]["pdf_reference"] = checks
                issues = checks["issues"]
            if issues or layout["status"] != "nominal_pattern_match" or layout["thread_verification_required"]:
                result["status"] = props["CADMCP_REVIEW"] = "hold"
                note = {"pattern_mismatch": "孔位或孔型与参考件不符。",
                        "outline_mismatch": "轮廓或厚度与参考件不符。",
                        "ambiguous_orientation": "孔组存在多个匹配方向，须核安装基准。"}.get(layout["status"], "")
                if layout["thread_verification_required"]:
                    note += "底孔不证明螺纹，须核原图。"
                if "reference_code_mismatch" in issues:
                    note += "参考规格与采购图图号不同。"
                if any(issue.startswith("reference_counterbore_") for issue in issues):
                    note += "沉孔标注或逐孔外圆待核。"
                if "reference_leader_target_conflict" in issues:
                    note += "孔注引线与参考孔型冲突。"
                if "reference_thread_position_conflict" in issues:
                    note += "螺纹符号与参考孔位冲突，须核引线。"
                elif any("thread" in issue for issue in issues):
                    note += "螺纹数量或孔径与参考规格待核。"
                notes = result["drawing"]["notes"]
                if len(notes) >= 8:
                    notes[7] = "孔位或螺纹等差异详见源文件比对记录。"
                else:
                    notes.append(note)
                props[f"CADMCP_NOTE_{min(7, len(notes)-1)}"] = notes[min(7, len(notes)-1)]
        if thread_trial:
            from ..learn.plate_thread_trial import trial_part

            trial = trial_part(result)
            if "part" in trial:
                trial["sw_drawing_check"] = check_plate_drawing(trial)
                if edge_trial_allowance_mm is not None:
                    from ..plate_edge_trial import edge_options

                    review = edge_options(trial, edge_trial_allowance_mm)
                    for option in review["options"]:
                        if "part" in option:
                            option["sw_drawing_check"] = check_plate_drawing(option)
                    trial["edge_review"] = review
            result["thread_trial"] = trial
        result["sw_drawing_check"] = check_plate_drawing(result)
        if result["sw_drawing_check"]["status"] == "hold":
            result["status"] = result["part"]["properties"]["CADMCP_REVIEW"] = "hold"
        return {"ok": True, **result}

    def inspect_sw_part_links(self, files: list[str], assemblies: list[str] | None = None):
        from ..learn.part_dependencies import compare_part_links

        if not files:
            raise CadError(SPEC_INVALID, "supply SolidWorks part paths")
        paths = {}
        for group, ext in ((files, ".sldprt"), (assemblies or [], ".sldasm")):
            for file in group:
                path = Path(file)
                if not path.is_absolute() or path.suffix.lower() != ext:
                    raise CadError(SPEC_INVALID, f"expected an absolute {ext} path")
                path = path.resolve()
                self.policy.check_read(path)
                if path.suffix.lower() != ext or not path.is_file() or path in paths:
                    raise CadError(SPEC_INVALID, f"expected distinct existing {ext} files")
                paths[path] = ext
        target = self._target()
        adapter = target.adapter
        if adapter.cad != "solidworks" or not hasattr(adapter, "saved_model_links"):
            raise CadError(CAPABILITY_UNSUPPORTED, "select a SolidWorks desktop target")
        rows, contexts = [], []
        with target.lock:
            host = adapter.project_host_identity()
            digests = {path: _sha256(path) for path in paths}
            for path, ext in paths.items():
                references = adapter.saved_model_links(path)
                if adapter.project_host_identity() != host:
                    raise CadError(CHECKS_NOT_PASSED, f"host changed while checking {path.name}")
                group = rows if ext == ".sldprt" else contexts
                group.append(dict(file=str(path), sha256=digests[path], references=references))
            for path, digest in digests.items():
                if _sha256(path) != digest:
                    raise CadError(CHECKS_NOT_PASSED, f"file changed while checking {path.name}")
        return dict(ok=True, host=host,
                    **compare_part_links(rows, self.learned.corpus if self.learned else None, contexts))

    def find_similar(self, kind: str | None = None, bbox_mm: list[float] | None = None, material: str | None = None,
                     text: str = "", limit: int = 10, *, drawing_code: str | None = None,
                     revision: str | None = None, source_dir: str | None = None) -> dict[str, Any]:
        has_exact_filter = any(value and value.strip() for value in (drawing_code, revision, source_dir))
        if not (bbox_mm or material or text.strip() or has_exact_filter):
            raise CadError(SPEC_INVALID, "至少给出尺寸、材料、关键字、完整图号、版次或源目录")
        if source_dir and not (Path(source_dir.strip()).is_absolute() or PureWindowsPath(source_dir.strip()).is_absolute()):
            raise CadError(SPEC_INVALID, "source_dir 应填写归档目录的绝对路径")
        items = self._learned().find_similar(kind, bbox_mm, material, text, limit,
                                            drawing_code=drawing_code, revision=revision, source_dir=source_dir)
        return {"ok": True, "items": items}

    # ---------- 修改现有模型 ----------
    def _work_file(self, file: str, *, session: ChangeSession | None = None) -> Path:
        s = session or self._session()
        p = Path(file)
        p = (p if p.is_absolute() else s.work / p).resolve()
        if s.work.resolve() not in p.parents or not p.is_file():
            raise CadError(DOC_NOT_FOUND, f"{file} is not in this change session's workspace",
                           hint="先用 cad_change_begin(project, sources=[原文件或目录]) 把文件复制进工作区；可用文件："
                                + str(sorted(q.relative_to(s.work).as_posix() for q in s.work.rglob('*') if q.is_file())[:20]))
        return p

    def _work_origin(self, adapter: CadAdapter, path: Path, *, session: ChangeSession | None = None) -> str | None:
        session = session or self._session()
        candidates = [(adapter.document_version(Path(rel).name)[1], original)
                      for rel, original in session.source_paths.items()
                      if adapter.document_key(session.work / rel) == adapter.document_key(path)]
        return max(candidates)[1] if candidates else None

    def _work_dependencies(self, adapter: CadAdapter, *, root: Path | None = None,
                           session: ChangeSession | None = None, direct_roots: Collection[Path] | None = None) -> dict[Path, set[Path]]:
        session = session or self._session()
        work = session.work
        files = adapter.native_documents(work, ("part", "assembly", "drawing"))
        active = {adapter.document_key(path): path for path in files}
        copies = {adapter.document_key(Path(source)): active[key] for rel, source in session.source_paths.items()
                  if (key := adapter.document_key(work / rel)) in active}
        by_name: dict[str, list[Path]] = {}
        for (_, name), path in active.items():
            by_name.setdefault(name, []).append(path)
        part_extension = adapter.ext["part"].lower()
        reference_extensions = {adapter.ext[kind].lower() for kind in ("assembly", "drawing")}
        distinct_part_extension = part_extension not in reference_extensions
        dependencies: dict[Path, set[Path]] = {}
        pending = deque(direct_roots if direct_roots is not None else [root] if root is not None else files)
        while pending:
            path = pending.popleft()
            if path in dependencies:
                continue
            deps = dependencies[path] = set()
            if distinct_part_extension and Path(adapter.document_version(path.name)[0]).suffix.lower() == part_extension:
                continue
            for reference in adapter.references(path) or ():
                ref = Path(reference.replace("\\", "/"))
                candidate = ref if ref.is_absolute() else path.parent / ref
                key = adapter.document_key(candidate)
                dependency = active.get(key) or copies.get(key)
                if dependency is None and ref.parent == Path(".") and not ref.drive:
                    alternatives = by_name.get(key[1], [])
                    if len(alternatives) > 1:
                        raise CadError(NATIVE_ERROR, f"ambiguous native reference {reference!r} in {path}",
                                       hint="请明确该装配或工程图引用的文件路径")
                    if alternatives:
                        dependency = alternatives[0]
                if dependency is not None:
                    deps.add(dependency)
            if root is not None and direct_roots is None:
                pending.extend(sorted(deps - dependencies.keys()))
        return dependencies

    @staticmethod
    def _refresh_order(path: Path, dependencies: dict[Path, set[Path]], *, also: Collection[Path] = (),
                       include: Collection[Path] = ()) -> list[Path]:
        roots = {path, *also}
        affected = roots | set(include)
        while added := {user for user, refs in dependencies.items() if user not in affected and refs & affected}:
            affected.update(added)
        graph = {user: dependencies.get(user, set()) & affected for user in sorted(affected)}
        try:
            return [user for user in TopologicalSorter(graph).static_order() if user not in roots]
        except CycleError as exc:
            raise CadError(NATIVE_ERROR, f"circular native references for {path}", native_code=str(exc)) from exc

    def _written_work_file(self, adapter: CadAdapter, previous: Path, result: dict[str, Any]) -> Path:
        written = self._work_file(result.get("native_file") or str(previous))
        if (adapter.document_key(written) != adapter.document_key(previous)
                or adapter.document_version(written.name)[1] < adapter.document_version(previous.name)[1]):
            raise CadError(NATIVE_ERROR, f"unexpected native save path {written} for {previous}")
        return written

    @staticmethod
    def _validate_saved_native_edit(adapter: CadAdapter, path: Path, record: dict) -> None:
        try:
            if adapter.current_document(path) == path and _sha256(path) == record["sha256"]:
                return
        except FileNotFoundError:
            pass
        raise CadError(CHECKS_NOT_PASSED, f"{path.name} differs from its verified native edit",
                       hint="重新编辑该原生模型，或回滚到已验证的工作文件")

    def _verify_saved_datum_edit(self, adapter: CadAdapter, path: Path, record: dict) -> None:
        if "datums" in record:
            self._validate_saved_native_edit(adapter, path, record)
            adapter.verify_saved_datums(path, read_saved_datums(record["datums"]))
            self._validate_saved_native_edit(adapter, path, record)

    def _retain_working_datum_edits(self, session: ChangeSession, adapter: CadAdapter, saved: dict[Path, Path]) -> None:
        for original, current in saved.items():
            relative = original.relative_to(session.work).as_posix()
            if (record := session.verified_native_edits.get(relative)) and "datums" in record:
                verified = self._preserve_saved_controls(adapter, current, record)
                del session.verified_native_edits[relative]
                session.verified_native_edits[current.relative_to(session.work).as_posix()] = verified

    @staticmethod
    def _datum_edit_proof(result, datums, digest_key):
        proof = result.get("saved_edit_verification")
        if not datums:
            return proof
        digest = result["regen"][digest_key]
        if proof is not None and proof["sha256"] != digest:
            raise CadError(CHECKS_NOT_PASSED, "saved native controls and coordinate systems used different files")
        return {**(proof or {"sha256": digest, "commands": []}), "datums": [datum.record() for datum in datums]}

    @staticmethod
    def _preserve_saved_controls(adapter: CadAdapter, path: Path, previous: dict | None, current: dict | None = None) -> dict:
        from ..edit import verify_saved_controls

        datums = {datum["name"].casefold(): datum for proof in (previous, current) if proof for datum in proof.get("datums", ())}
        datum_fields = {"datums": list(datums.values())} if datums else {}
        if previous is None:
            return {"sha256": current["sha256"],
                    "configurations": [{"configuration": current.get("configuration"), "commands": current["commands"]}],
                    **datum_fields}

        def key(command):
            op = command["op"]
            if adapter.cad == "creo" and op in {"set_variable", "set_property"}:
                op = "parameter"
            return op, command["name"].casefold()

        configurations = {record["configuration"]: {key(command): command for command in record["commands"]}
                          for record in previous["configurations"]}
        if current is not None:
            changes = {key(command): command for command in current["commands"]}
            for controls in configurations.values():
                for identity, command in changes.items():
                    if command["op"] == "set_property":
                        controls.pop(identity, None)
            configurations.setdefault(current.get("configuration"), {}).update(changes)

        digest = _sha256(path)
        if current is not None and current["sha256"] != digest:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed before preserving its saved control values")
        verified = []
        for configuration, controls in configurations.items():
            if controls:
                native = adapter.inspect_saved_controls(path, configuration)
                if configuration is not None and native.get("configuration") != configuration:
                    raise CadError(CHECKS_NOT_PASSED, f"could not reopen saved configuration {configuration!r} for {path.name}")
                verified.append({"configuration": configuration, "commands": verify_saved_controls(native, list(controls.values()))})
        if datums:
            adapter.verify_saved_datums(path, read_saved_datums(datum_fields["datums"]))
        if _sha256(path) != digest or adapter.current_document(path) != path:
            raise CadError(CHECKS_NOT_PASSED, f"{path.name} changed during verification of earlier native edits")
        return {"sha256": digest, "configurations": verified, **datum_fields}

    def _work_external_inputs(self, adapter: CadAdapter, owners: Collection[Path], dependencies: dict[Path, set[Path]],
                              saved: dict[Path, Path], preload: tuple[Path, ...] = (), *,
                              session: ChangeSession | None = None) -> WorkingExternalInputs:
        session = session or self._session()
        work = session.work
        direct = {}
        ordered = ()
        if adapter.cad == "creo":
            try:
                ordered = tuple(TopologicalSorter({owner: dependencies.get(owner, set()) for owner in sorted(owners)}).static_order())
            except CycleError as exc:
                raise CadError(NATIVE_ERROR, "circular Creo references in revision inputs", native_code=str(exc)) from exc
        for original in sorted(owners):
            owner = saved.get(original, original)
            expected = {saved.get(child, child) for child in dependencies.get(original, ())}
            inputs = self._reference_closure(original, dependencies) if ordered else set()
            workspace_models = (saved.get(child, child) for child in ordered if child in inputs)
            persisted = adapter.reference_paths(owner, tuple(dict.fromkeys((*workspace_models, *preload))))
            if persisted is None:
                continue
            refs = direct[original] = set()
            source_keys = {adapter.document_key(Path(source)) for child in expected
                           if (source := self._work_origin(adapter, child, session=session)) is not None}
            expected_names = {adapter.document_key(child)[1] for child in expected}
            for ref in persisted - expected:
                key = adapter.document_key(ref)
                if (ref.is_relative_to(work) or key in source_keys
                        or (adapter.cad == "creo" and key[1] in expected_names)):
                    raise CadError(NATIVE_ERROR, f"{owner.name} references a different saved workspace model: {ref}")
                refs.add(ref)
        snapshot = self._capture_external_snapshot(adapter, set().union(*direct.values()), *session.private_roots)
        adapter.require_cold_external_references(set(snapshot.digests))
        return WorkingExternalInputs(direct, snapshot)

    def _baseline_external_inputs(self, adapter: CadAdapter, roots: Iterable[Path],
                                  dependencies: dict[Path, set[Path]]) -> WorkingExternalInputs | None:
        if not adapter.tracks_external_references:
            return None
        roots = set(roots)
        owners = roots.union(*(self._reference_closure(root, dependencies) for root in roots))
        return self._work_external_inputs(adapter, owners, dependencies, {})

    def _verify_work_external_inputs(self, baseline: WorkingExternalInputs | None, current: WorkingExternalInputs,
                                     editable_owner: Path | None = None) -> None:
        if baseline is None:
            return
        self._verify_external_snapshot(baseline.snapshot)
        for owner, actual in current.direct.items():
            expected = baseline.direct.get(owner, set())
            if owner != editable_owner and actual != expected:
                raise CadError(CHECKS_NOT_PASSED, f"external native references changed during revision of {owner.name}",
                               hint=f"missing={sorted(map(str, expected - actual))}, unexpected={sorted(map(str, actual - expected))}")
        for path in sorted(current.snapshot.digests.keys() & baseline.snapshot.digests.keys()):
            if current.snapshot.digests[path] != baseline.snapshot.digests[path]:
                raise CadError(CHECKS_NOT_PASSED, f"external native reference changed during revision: {path}")
            expected = baseline.snapshot.references.get(path, set())
            actual = current.snapshot.references.get(path, set())
            if expected != actual:
                raise CadError(CHECKS_NOT_PASSED, f"external native reference changed during revision: {path}",
                               hint=f"missing={sorted(map(str, expected - actual))}, unexpected={sorted(map(str, actual - expected))}")

    def _verify_measured_external_inputs(self, measurement: dict, inputs: WorkingExternalInputs, owners: set[Path]) -> None:
        roots = set().union(*(inputs.direct.get(owner, set()) for owner in owners))
        allowed = inputs.snapshot.reachable(roots)
        work = self._session().work
        for raw, digest in measurement["references"].items():
            path = Path(raw)
            if not path.is_relative_to(work) and (path not in allowed or inputs.snapshot.digests[path] != digest):
                raise CadError(CHECKS_NOT_PASSED, f"assembly measured an unverified external native reference: {path}")

    def _working_native_inputs(self, adapter: CadAdapter, root: Path, dependencies: dict[Path, set[Path]],
                               saved: dict[Path, Path], preload: tuple[Path, ...], baseline: WorkingExternalInputs | None,
                               *, editable_owner: Path | None = None, session: ChangeSession | None = None) -> WorkingNativeInputs:
        session = session or self._session()
        work = session.work
        owners = {root} | self._reference_closure(root, dependencies)
        references, native_sha256 = {}, {}
        for original in sorted(owners):
            owner = saved.get(original, original)
            if owner.resolve() != owner or adapter.current_document(owner) != owner:
                raise CadError(NATIVE_ERROR, f"{owner.name} is no longer a current saved workspace input")
            native_sha256[owner.relative_to(work).as_posix()] = _sha256(owner)
        external = self._work_external_inputs(adapter, owners, dependencies, saved, preload, session=session)
        self._verify_work_external_inputs(baseline, external, editable_owner)
        for original in owners:
            internal = {saved.get(child, child) for child in dependencies.get(original, ())}
            if internal or original in external.direct or original == root:
                references[saved.get(original, original)] = internal | external.direct.get(original, set())
        return WorkingNativeInputs(references | external.snapshot.references, native_sha256, external.snapshot)

    def _verify_working_native_inputs(self, adapter: CadAdapter, inputs: WorkingNativeInputs, operation: str, *,
                                      session: ChangeSession | None = None) -> dict[Path, str]:
        work = (session or self._session()).work
        paths = inputs.workspace_digests(work)
        self._verify_external_snapshot(inputs.external)
        for path, digest in paths.items():
            if adapter.current_document(path) != path or path.resolve() != path or _sha256(path) != digest:
                raise CadError(NATIVE_ERROR, f"native files changed while {operation}: {path}")
        return paths

    @staticmethod
    def _verify_pilot_print(label, targets, evidence):
        if not targets:
            return
        from ..adapters.solidworks.hole_note_print import OpFailed, replay_pilot_notes

        try:
            replay_pilot_notes(targets, evidence.get("hole_note_print_checks", ()))
        except (OpFailed, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label}: cannot verify side pilot notes", hint=str(exc)) from exc
        evidence["saved_pilot_notes"] = targets

    @staticmethod
    def _slot_targets(plan, models):
        from ..adapters.solidworks.open_slot import planned

        owner = models.get(plan.model)
        return slot_note_plan(plan) + planned(plan, owner.resolved if owner else None)

    @staticmethod
    def _verify_slot_print(label, targets, evidence, *, pdf=None):
        if not targets:
            return
        from ..adapters.solidworks.hole_note_print import OpFailed, replay_slot_notes

        try:
            checks = evidence.get("hole_note_print_checks", ())
            replay_slot_notes(targets, checks)
            if any("stepped_slot" in target for target in targets):
                from ..adapters.solidworks.pitch_print import verify_print

                rows = [row["stepped_slot"]["labels"] for row in checks if row.get("stepped_slot")]
                if pdf is None or not rows or not rows[0] or any(row != rows[0] for row in rows):
                    raise ValueError("missing or inconsistent stepped slot ordinate labels")
                evidence["stepped_slot_ordinate_checks"] = verify_print(pdf, rows[0], _sha256(pdf))
        except (OpFailed, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{label}: cannot verify slot notes", hint=str(exc)) from exc
        evidence["saved_slot_notes"] = targets

    def _replay_released_pilots(self, adapter, drawing, references, pdf, targets, slots=()):
        label = f"released PDF for {drawing.name}"
        notes = adapter.read_saved_pilot_notes(drawing, references)
        proof = self._inspect_drawing_print_details(pdf, label, (), (), hole_notes=notes)
        self._verify_pilot_print(label, targets, proof)
        self._verify_slot_print(label, slots, proof, pdf=pdf)
        return proof

    def _export_work_pdf(self, adapter: CadAdapter, drawing: Path, destination: Path, preload: tuple[Path, ...],
                         inputs: WorkingNativeInputs, *,
                         side_cuts=(), drawing_plan=None, expected_notes=(), expected_designer=None, expected_pilots=(),
                         expected_slots=(),
                         sheet_size: tuple[float, float] | None = None,
                         expected_sheets: tuple[tuple[float, float] | None, ...] | None = None,
                         views: list[dict] | None = None, session: ChangeSession | None = None,
                         bom_table_layouts: tuple[dict, ...] = (),
                         review_content: bool = False, review=None) -> dict[str, Any]:
        operation = f"exporting {drawing.name}"
        label = f"working PDF for {drawing.name}"
        self._verify_working_native_inputs(adapter, inputs, operation, session=session)
        with TemporaryDirectory(prefix=".cadmcp-drawing-pdf-", dir=destination.parent) as folder:
            staged = Path(folder) / destination.name
            from ..view_dimensions import corner_note_plan, verify_corner_notes

            corners = corner_note_plan(drawing_plan) if adapter.cad == "solidworks" else []
            output, readback = adapter.export_working_pdf(drawing, staged, preload, inputs.references,
                                                          **({"review": review} if review is not None else {}),
                                                          **({"check_corners": True} if corners else {}))
            if output.resolve() != staged.resolve() or not has_pdf_signature(staged):
                raise CadError(NATIVE_ERROR, f"CAD did not produce a drawing PDF for {drawing.name}")
            if sheet_size is not None:
                if isinstance(readback, DrawingReferenceReadback) and any("native_iso_scale" in view or "native_side_scale" in view for view in views or ()):
                    try:
                        views = bind_saved_print_views(views, readback.isometric_views)
                    except ValueError as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{label} failed native view readback", hint=str(exc)) from exc
                evidence = self._inspect_pdf(staged, sheet_size, label, views=views)
            else:
                evidence = self._inspect_native_pdf(staged, expected_sheets, label)
            balloons, notes, hole_notes, floor_finishes, title_cells, title_metadata, bore_depths = (), (), (), (), (), (), ()
            if isinstance(readback, DrawingReferenceReadback):
                bom_table_layouts = readback.bom_table_layouts or bom_table_layouts
                balloons = readback.circular_bom_balloons
                notes = readback.technical_notes
                hole_notes = readback.hole_notes
                floor_finishes = readback.pocket_floor_finishes
                title_cells = readback.title_treatment_cells
                title_metadata = readback.title_metadata_cells
                bore_depths = readback.shaft_bore_depths
            if corners:
                try:
                    evidence["corner_chamfer_checks"] = verify_corner_notes(
                        staged, corners, getattr(readback, "corner_notes", ()))
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{label} failed corner callout validation", hint=str(exc)) from exc
            if side_cuts:
                from ..pdf_delivery import inspect_side_hole_section_print

                try:
                    evidence["side_section_print_checks"] = [
                        row for cut, scale in side_cuts for row in inspect_side_hole_section_print(staged, cut, scale)]
                except (OSError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{label} failed side-hole section validation", hint=str(exc)) from exc
            designer = expected_designer or getattr(drawing_plan, "title_block", {}).get("designer")
            evidence.update(self._inspect_drawing_print_details(staged, label, bom_table_layouts, balloons, notes, hole_notes,
                                                                floor_finishes=floor_finishes, title_cells=title_cells,
                                                                title_metadata=title_metadata, review_content=review_content,
                                                                require_ai=adapter.cad == "solidworks" and designer == "AI"))
            if adapter.cad == "solidworks":
                self._verify_pilot_print(label, expected_pilots or pilot_note_plan(drawing_plan), evidence)
                self._verify_slot_print(label, expected_slots or slot_note_plan(drawing_plan), evidence, pdf=staged)
            if adapter.cad == "solidworks" and (expected_notes or getattr(drawing_plan, "parameterized_notes", False)):
                from ..pdf_delivery import verify_planned_notes

                try:
                    evidence["planned_note_check"] = verify_planned_notes(
                        expected_notes or drawing_plan.notes, evidence.get("technical_note_print_checks", ()))
                except ValueError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{label}: {exc}") from exc
            if drawing_plan is not None and adapter.cad == "solidworks":
                self._check_hole_frame(staged, drawing_plan, evidence, review=review_content)
                self._check_leaders(staged, drawing_plan, evidence, review=review_content)
                if getattr(drawing_plan, "dims", None):
                    from ..adapters.solidworks.part_drawing_geometry import verify_formed_pitch_print

                    try:
                        pitches = readback.formed_pitches if isinstance(readback, DrawingReferenceReadback) else ()
                        if pitch := verify_formed_pitch_print(staged, drawing_plan, pitches):
                            evidence["formed_pitch_print_check"] = pitch
                    except (ValueError, OSError, KeyError, TypeError) as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"{label} failed formed pitch print validation",
                                       hint=str(exc)) from exc
            if bore_depths:
                try:
                    evidence["shaft_bore_depth_print_checks"] = verify_shaft_bore_depth_print(staged, bore_depths)
                except ShaftBoreDepthPrintError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{label} has {exc}",
                                   details={"shaft_bore_depth_print_checks": exc.checks}) from exc
                except (OSError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"{label} failed shaft bore depth print validation", hint=str(exc)) from exc
            self._verify_working_native_inputs(adapter, inputs, operation, session=session)
            staged.replace(destination)
            loaded = readback.loaded if isinstance(readback, DrawingReferenceReadback) else readback
            if isinstance(readback, DrawingReferenceReadback) and readback.suppressed:
                evidence["suppressed_native_references"] = {str(path): sorted(map(str, refs)) for path, refs in sorted(readback.suppressed.items())}
            return {**evidence, "loaded_native_references": {str(path): sorted(map(str, refs)) for path, refs in sorted(loaded.items())}}

    # ----- 引用查找（工作区外：policy.read_allow 下的共享盘/PDM 检出目录）-----
    def _ref_index(self, t: Target, root: Path) -> dict[str, list[str]]:
        """root 下所有装配/工程图 → 其引用（按修改时间增量更新，缓存到工作区根目录）。"""
        cache_file = self.policy.workspace_root / "where_used_index.json"
        if not hasattr(self, "_refcache"):
            try:
                self._refcache = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._refcache = {}
        out: dict[str, list[str]] = {}
        dirty = False
        for q in t.adapter.native_documents(root, ("assembly", "drawing")):
            key = str(q.resolve())
            mt = q.stat().st_mtime
            hit = self._refcache.get(key)
            if not hit or hit[0] != mt:
                hit = [mt, t.adapter.references(q) or []]
                self._refcache[key] = hit
                dirty = True
            out[key] = hit[1]
        if dirty:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(self._refcache, ensure_ascii=False), encoding="utf-8")
        return out

    def _external_users(self, t: Target, originals: list[Path]) -> tuple[list[Path], list[dict[str, Any]]]:
        """工作区外引用 originals 的装配/工程图（传递：零件 → 装配 → 装配图）。返回 (文件, 提示)。"""
        s = self._session()
        notes: list[dict[str, Any]] = []
        if not self.policy.read_allow:
            notes.append({"rule": "E015", "severity": "warning", "target": "policy.read_allow",
                          "message": "未配置 read_allow，无法检查共享盘上其他引用此文件的装配/工程图",
                          "hint": "在 policy 中配置设计库根目录；或把整个项目目录作为 sources 复制进来"})
            return [], notes
        index: dict[str, list[str]] = {}
        for root in self.policy.read_allow:
            if root.exists():
                index.update(self._ref_index(t, root))
        by_name: dict[str, list[tuple[str, str]]] = {}  # 反向索引：被引用文件名 → [(引用者, 存储路径)]
        for user, refs in index.items():
            for r in refs:
                name = t.adapter.document_version(Path(r.replace("\\", "/")).name)[0].casefold()
                by_name.setdefault(name, []).append((user, r))
        found: list[Path] = []
        frontier = [o.resolve() for o in originals]
        seen = set(frontier)
        while frontier:
            tgt = frontier.pop(0)
            target_key = t.adapter.document_key(tgt)
            for user, r in by_name.get(target_key[1], []):
                up = Path(user)
                if up in seen:
                    continue
                rp = Path(r.replace("\\", "/"))
                cand = rp if rp.is_absolute() else up.parent / rp
                if t.adapter.document_key(cand) != target_key:
                    if rp.is_absolute() or rp.parent != Path(".") or cand.exists():
                        continue
                    if t.adapter.current_document(cand) is not None:
                        continue
                    notes.append({"rule": "E016", "severity": "warning", "target": str(up),
                                  "message": f"{up.name} 引用的 {r} 找不到原路径，按同名判定为引用本文件",
                                  "hint": "确认它确实用的是这个零件"})
                seen.add(up)
                frontier.append(up)
                found.append(up)
        return found, notes  # 含已在工作区中的；调用方按 source_paths 过滤

    def _by_folder(self, files: list[Path]) -> dict[str, int]:
        """按项目文件夹（read_allow 根下第一级目录）汇总数量，便于判断影响了哪些项目。"""
        out: dict[str, int] = {}
        for q in files:
            root = next((r for r in self.policy.read_allow if r in q.resolve().parents), None)
            key = q.resolve().relative_to(root).parts[0] if root else str(q.parent)
            out[key] = out.get(key, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    @staticmethod
    def _bind_source_copies(t: Target, s: ChangeSession, packaged: dict[Path, Path] | None = None, *,
                           require_mapped: bool = False) -> dict[str, int]:
        copies = {**(packaged or {}),
                  **{path: Path(source) for rel, source in s.source_paths.items() if (path := s.work / rel).is_file()}}
        if s.reference_map:
            changes = t.adapter.bind_mapped_source_copies(
                copies, reference_map={Path(old): Path(source) for old, source in s.reference_map.items()},
                require_mapped=require_mapped)
        elif copies:
            changes = t.adapter.bind_source_copies(copies)
        else:
            return {}
        bound = {}
        for path, change in changes.items():
            rel = path.relative_to(s.work).as_posix()
            baseline = s.work_baselines.get(rel, s.source_hashes.get(rel))
            if baseline is not None and change.before_sha256.startswith(baseline):
                s.work_baselines[rel] = change.after_sha256[:len(baseline)]
                if require_mapped and not s.checkpoints and change.references:
                    s.initial_rebindings[rel] = (change.before_sha256, change.after_sha256)
            if (edit := s.verified_native_edits.get(rel)) is not None and edit["sha256"] == change.before_sha256:
                s.verified_native_edits[rel] = {**edit, "sha256": change.after_sha256}
            bound[rel] = change.references
        return bound

    @staticmethod
    def _present_sources(s: ChangeSession, adapter: CadAdapter) -> set[Path]:
        return {Path(source) for rel, source in s.source_paths.items()
                if (path := s.work / rel).is_file() or adapter.current_document(path) is not None}

    def _import_users(self, t: Target, users: list[Path]) -> list[str]:
        if not users:
            return []
        s = self._session()
        k, v = next(iter(s.source_paths.items()))
        src_root = Path(v).parents[len(Path(k).parts) - 1]
        out = []
        for q in users:
            q = q.resolve()
            if src_root in q.parents:
                rel = q.relative_to(src_root).as_posix()
            else:
                root = next(r for r in self.policy.read_allow if r in q.parents)
                rel = (Path("_ext") / root.name / q.relative_to(root)).as_posix()
            s.add_source(q, rel)
            out.append(rel)
        bound = self._bind_source_copies(t, s)
        if out:
            s.log("import_dependents", {"files": out}, {"bound_references": bound})
        return out

    def measure_screw_geometry(self, file, configuration=None):
        from ..screw_geometry import ScrewGeometry, measure_screw

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_screw_geometry", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot read screw profiles")
        path = self._work_file(file, session=session)
        if path.suffix.lower() != ".sldprt":
            raise CadError(SPEC_INVALID, "expected a saved workspace screw part")
        with target.lock:
            self.drawing_pool.require_document_headroom(target.adapter)
            digest = _sha256(path)
            try:
                data = measure(path, configuration)
                geometry = ScrewGeometry(sha256=digest, **data)
                if digest != _sha256(path) or (configuration is not None and geometry.configuration != configuration):
                    raise ValueError("screw file or configuration changed")
                dimensions = measure_screw(geometry)
            except (ValueError, TypeError, OSError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid screw geometry: {exc}") from exc
        return dict(file=file, screw_geometry=geometry.model_dump(mode="json"), dimensions=dimensions,
                    geometry_only=True, production_release=False)

    def measure_screw_gauges(self, file, groups, plan, min_opposed_gap_mm):
        from ..counterbore_joint import common_screws
        from ..gauge_readback import GaugeReadback, check_gauges

        session = self._session()
        target = self._target(session.target_id)
        adapter = target.adapter
        measure = getattr(adapter, "measure_screw_gauges", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot measure assembly gauges")
        path = self._work_file(file, session=session)
        if path.suffix.lower() != ".sldasm":
            raise CadError(SPEC_INVALID, "expected a workspace gauge assembly")
        try:
            report = common_screws(groups, min_opposed_gap_mm)
        except ValueError as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        choice = report if plan == "common" else report["grouped_plan"]
        if plan not in ("common", "grouped") or not choice or choice["status"] != "review":
            raise CadError(SPEC_INVALID, "no feasible selection for the requested gauge plan")
        with target.lock:
            self.drawing_pool.require_document_headroom(adapter, assembly=True)
            digest = _sha256(path)
            saved = adapter.saved_reference_paths(path, path.parent)
            if not saved or len(saved) > 512 or any(p.suffix.lower() != ".sldprt" for p in saved):
                raise CadError(CHECKS_NOT_PASSED, "expected direct gauge parts only")
            refs = {self._work_file(str(p), session=session) for p in saved}
            digests = {p: _sha256(p) for p in refs}
            digests[path] = digest
            try:
                data = measure(path, refs)
                if any(_sha256(p) != expected for p, expected in digests.items()):
                    raise ValueError("gauge files changed during measurement")
                reading = GaugeReadback(plan=plan, source=digest, occurrences=data["occurrences"])
                check = check_gauges(groups, report, reading)
                if (len(data["bindings"]) != len(reading.occurrences)
                        or {row["instance"] for row in data["bindings"]} != {g.instance for g in reading.occurrences}
                        or {Path(row["path"]) for row in data["bindings"]} != refs):
                    raise ValueError("gauge bindings do not match measured occurrences and files")
                bindings = [dict(row, path=Path(row["path"]).relative_to(session.work).as_posix(),
                                 sha256=digests[Path(row["path"])]) for row in data["bindings"]]
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid gauge measurement: {exc}") from exc
        return dict(file=file, sha256=digest, configuration=data["configuration"], bindings=bindings,
                    gauge_readback=reading.model_dump(mode="json"), gauge_check=check, production_release=False)

    def measure_side_locators(self, base_file, mate_file, request, *, discover=False):
        from .. import locator_discovery
        from ..side_locator import InstalledLocatorPair, InstalledSideLocator, LocatorPair, SideLocator, review

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_side_locator", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot inspect native side locators")
        files = [base_file, mate_file]
        paths = [self._work_file(name, session=session) for name in files]
        with target.lock:
            try:
                assembly = None
                if isinstance(request, InstalledLocatorPair if discover else InstalledSideLocator):
                    self.drawing_pool.require_document_headroom(target.adapter, assembly=True)
                    root = self._work_file(request.assembly_file, session=session)
                    structure = self.read_assembly_structure(request.assembly_file)
                    assembly = dict(file=request.assembly_file, configuration=structure["configuration"],
                                    sha256=structure["native_sha256"][str(root)])
                    request = request.bind(structure, paths)
                else:
                    request = (LocatorPair if discover else SideLocator).model_validate(request)
                members = [request.base, request.mate]
                data = []
                study = None
                for idx, (path, member) in enumerate(zip(paths, members, strict=True)):
                    self.drawing_pool.require_document_headroom(target.adapter)
                    if _sha256(path) != member.sha256:
                        raise ValueError("part digest mismatch")
                    if discover and idx == 1:
                        study = locator_discovery.plan(request, data[0])
                    reading = measure(path, member, request, base=idx == 0, **({"study": study} if study else {}))
                    if reading["configuration"] != member.configuration or reading["sha256"] != member.sha256:
                        raise ValueError("file or configuration mismatch")
                    data.append(reading["data"])
                if any(_sha256(p) != m.sha256 for p, m in zip(paths, members, strict=True)):
                    raise ValueError("part changed during measurement")
                if assembly and _sha256(root) != assembly["sha256"]:
                    raise ValueError("assembly changed during measurement")
                result = (locator_discovery.summarize(request, data[0], study, data[1]) if discover
                          else review(request, *data))
                return dict(result, files=files, request=request.model_dump(mode="json"),
                            assembly=assembly, assembly_pose_verified=assembly is not None)
            except (KeyError, TypeError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid side locator evidence: {exc}") from exc

    def measure_socket(self, file, probe, configuration=None, access=None):
        from ..socket_measurement import check_socket

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_socket", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot sample socket walls")
        path = self._work_file(file, session=session)
        with target.lock:
            self.drawing_pool.require_document_headroom(target.adapter)
            digest = _sha256(path)
            reading = measure(path, configuration, probe)
            active = reading.get("configuration")
            configs = reading.get("configurations") or []
            if (digest != reading.get("sha256") or digest != _sha256(path) or not active or active not in configs
                    or (configuration is None and len(configs) != 1)
                    or (configuration is not None and active != configuration)):
                raise CadError(CHECKS_NOT_PASSED, "file or active configuration mismatch")
            try:
                result = check_socket(probe, reading["walls"], access, boundary_points=reading["boundary_points"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid socket measurement: {exc}") from exc
        return dict(result, file=file, configuration=active, sha256=digest)

    def measure_face_clearance(self, file, probe, tolerance_mm):
        from ..face_probe import compare

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_face_clearance", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot measure planar boundaries")
        path = self._work_file(file, session=session)
        with target.lock:
            if getattr(target.adapter, "guard_native_builds", False) is True:
                self.drawing_pool.require_document_headroom(target.adapter)
            if _sha256(path) != probe.native_sha256:
                raise CadError(CHECKS_NOT_PASSED, "native file does not match the face probe")
            try:
                hits = measure(path, probe)
                result = compare(probe, hits, tolerance_mm)
            except (TypeError, ValueError, ArithmeticError) as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid face measurement: {exc}") from exc
            if _sha256(path) != probe.native_sha256:
                raise CadError(CHECKS_NOT_PASSED, "part changed during measurement")
        return dict(ok=True, **result)

    def measure_mass_frame(self, file: str, configuration: str | None = None) -> dict:
        from ..part_comparison import MassFrame

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_mass_frame", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot measure part inertia")
        path = self._work_file(file, session=session)
        with target.lock:
            if getattr(target.adapter, "guard_native_builds", False) is True:
                self.drawing_pool.require_document_headroom(target.adapter)
            digest = _sha256(path)
            try:
                frame = MassFrame.model_validate(measure(path, configuration))
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, f"invalid mass frame: {exc}") from exc
            if (digest != frame.sha256 or digest != _sha256(path)
                    or (configuration is None and len(frame.configurations) != 1)
                    or (configuration is not None and frame.configuration != configuration)):
                raise CadError(CHECKS_NOT_PASSED, "file or active configuration mismatch")
        return dict(ok=True, mass_frame=frame.model_dump(), uniform_density_assumed=True, production_release=False)

    def recheck_placed_solids(self, request):
        from ..learn.placed_pair import assess_pair, bind_export, resolve_pair
        from .station_input import _file_state, _installed_snapshot, _part_export

        session = self._session()
        target = self._target(session.target_id)
        adapter = target.adapter
        measure = getattr(adapter, "measure_placed_pair", None)
        if not callable(measure):
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot place temporary part bodies")
        paths = [self._work_file(m.file, session=session) for m in request.members]
        checked = {}
        try:
            with target.lock:
                snapshot = _installed_snapshot(self.policy, request, checked=checked, max_files=4096)
                members = resolve_pair(request, snapshot)

                def verify():
                    if any(path.suffix.lower() != ".sldprt" or _sha256(path) != member["sha256"]
                           for path, member in zip(paths, members, strict=True)):
                        raise CadError(CHECKS_NOT_PASSED, "working part differs from captured occurrence")
                    if any(_file_state(path) != state for path, (state, _) in checked.items()):
                        raise CadError(CHECKS_NOT_PASSED, "native reference changed during measurement")

                verify()
                with ExitStack() as pin_stack:
                    pin = getattr(adapter, "single_project", None)
                    if callable(pin) and getattr(adapter, "_project_pid", None) is None:
                        pid = pin_stack.enter_context(pin())
                        pin_stack.enter_context(adapter.project_memory(pid))
                    result = measure(paths, members, lambda: self.drawing_pool.require_document_headroom(adapter))
                # Avoid loading the STEP kernel while native bodies are still resident.
                placed = [bind_export(member, source.export, lambda ref: _part_export(self.policy, ref))
                          if source.export else None
                          for source, member in zip(request.members, members, strict=True)]
                verify()
                return dict(ok=True, structure_sha256=request.structure_sha256,
                            assembly_sha256=request.assembly_sha256, configuration=request.configuration,
                            **assess_pair(members, result, placed))
        except (ValueError, KeyError, TypeError, IndexError, ArithmeticError, OSError, AttributeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"placed part check failed: {exc}") from exc

    def compare_part_properties(self, original: str, replica: str, original_configuration: str | None = None,
                                replica_configuration: str | None = None) -> dict[str, Any]:
        from ..part_comparison import PartReading, compare_parts

        session = self._session()
        target = self._target(session.target_id)
        measure = getattr(target.adapter, "measure_part_properties", None)
        if not measure:
            raise CadError(CAPABILITY_UNSUPPORTED, "target cannot measure saved part properties")
        paths = [self._work_file(name, session=session) for name in (original, replica)]
        if paths[0].samefile(paths[1]):
            raise CadError(SPEC_INVALID, "choose two distinct workspace files")
        with target.lock:
            digests = [_sha256(p) for p in paths]
            readings = []
            for path, config in zip(paths, (original_configuration, replica_configuration)):
                if getattr(target.adapter, "guard_native_builds", False) is True:
                    self.drawing_pool.require_document_headroom(target.adapter)
                try:
                    value = PartReading.model_validate(measure(path, config))
                except ValueError as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"invalid native reading of {path.name}: {exc}") from exc
                if (config is None and len(value.configurations) != 1) or (
                        config is not None and value.configuration != config):
                    raise CadError(CHECKS_NOT_PASSED, f"select an explicit configuration for {path.name}",
                                   hint=str(value.configurations))
                readings.append(value)
            result = compare_parts(*readings)
            compare_solids = getattr(target.adapter, "compare_part_solids", None)
            if compare_solids and all(len(v.bodies) == 1 for v in readings):
                if getattr(target.adapter, "guard_native_builds", False) is True:
                    self.drawing_pool.require_document_headroom(target.adapter)
                result["solid_coincidence"] = compare_solids(paths, [v.configuration for v in readings])
                if result["solid_coincidence"]["status"] == "no_match":
                    result["issues"].append("solid_coincidence")
            if [v.sha256 for v in readings] != digests or [_sha256(p) for p in paths] != digests:
                raise CadError(CHECKS_NOT_PASSED, "part identity changed during comparison")
        return {"ok": True, **result}

    def _measure_taps(self, adapter, path, walls, expected_sha256=None):
        measure = getattr(adapter, "inspect_with_hole_walls", None)
        if not measure or path.suffix.lower() != ".sldprt":
            raise CadError(CAPABILITY_UNSUPPORTED, "tap layout requires a SolidWorks part")
        digest = _sha256(path)
        if expected_sha256 is not None and digest != expected_sha256:
            raise CadError(CHECKS_NOT_PASSED, "tap source digest mismatch")
        self.drawing_pool.require_document_headroom(adapter)
        info = measure(path, walls, tap_layout=True)
        if _sha256(path) != digest:
            raise CadError(CHECKS_NOT_PASSED, "part changed during tap measurement")
        for feature in info["features"]:
            # Only the raw measurement from this read can establish the layout.
            feature.pop("tap_layout", None)
            if "tap_measurement" in feature:
                feature["tap_layout"] = resolve_tap_layout(feature.pop("tap_measurement"))
        return dict(info, source_sha256=digest)

    def _row_contact(self, adapter, out, pair, tap, plate, response):
        from ..learn.row_contact import row_contact

        if not callable(getattr(adapter, "export_contact_step", None)):
            raise CadError(CAPABILITY_UNSUPPORTED, "contact requires a saved configuration STEP export")
        with TemporaryDirectory(prefix=".contact-", dir=out) as folder:
            data = []
            for role, path, instance in (("tap", tap, pair.mate), ("plate", plate, pair.base)):
                self.drawing_pool.require_document_headroom(adapter, assembly=False)
                step = Path(folder) / (role + ".step")
                adapter.export_contact_step(path, instance.configuration, step)
                if not step.is_file() or not 0 < step.stat().st_size <= 16 * 1024**2:
                    raise CadError(CHECKS_NOT_PASSED, "contact STEP missing, empty or over 16 MiB")
                data.append(step.read_bytes())
        try:
            return row_contact(response, pair, *data)
        except ImportError as exc:
            raise CadError(CAPABILITY_UNSUPPORTED, "contact requires Open CASCADE (OCP)") from exc
        except (RuntimeError, ValueError) as exc:
            return dict(status="unverified", reason=str(exc), production_release=False)

    def compare_tap_selection(self, request: SelectionReview):
        request = SelectionReview.model_validate(request.model_dump())
        if request.tap_sources is None:
            raise CadError(SPEC_INVALID, "tap_sources required for native comparison")
        s = self._session()
        target = self._target(s.target_id)
        adapter = target.adapter
        with target.lock, ExitStack() as stack:
            files = {name: self._work_file(source.file, session=s)
                     for name, source in request.tap_sources.items()}
            expected, plates, walls = {}, {}, {}
            for name, source in request.tap_sources.items():
                for item in (source, source.direct_seat):
                    if item is None:
                        continue
                    path = self._work_file(item.file, session=s)
                    if expected.setdefault(path, item.sha256) != item.sha256:
                        raise CadError(CHECKS_NOT_PASSED, "conflicting digests for the same source")
                    if item is source.direct_seat:
                        if path == files[name]:
                            raise CadError(SPEC_INVALID, "direct seating requires two distinct parts")
                        plates[name] = path
                        walls.setdefault(path, set()).add(item.counterbore_feature)
            pin = getattr(adapter, "single_project", None)
            if callable(pin) and getattr(adapter, "_project_pid", None) is None:
                pid = stack.enter_context(pin())
                stack.enter_context(adapter.project_memory(pid))
            pair = None
            bounds = None
            references = {}
            if assembly := request.seat_assembly:
                root = self._work_file(assembly.file, session=s)
                if _sha256(root) != assembly.sha256:
                    raise CadError(CHECKS_NOT_PASSED, "seat assembly digest mismatch")
                self.drawing_pool.require_document_headroom(adapter, assembly=True)
                structure = (self.read_assembly_structure(assembly.file, solid_bounds=True) if assembly.survey_shanks
                             else self.read_assembly_structure(assembly.file))
                first = next(iter(request.tap_sources))
                try:
                    pair = assembly.bind(structure, root, files[first], plates[first], request.tap_sources[first])
                    references = {Path(p): h for p, h in structure["native_sha256"].items()}
                    if assembly.survey_shanks:
                        bounds = structure["part_bounds_mm"]
                        parts = {"/".join(row["path"]) for row in structure["locations"]
                                 if Path(row["definition"].rsplit("|", 1)[0]).suffix.lower() != ".sldasm"}
                        if set(bounds) != parts:
                            raise ValueError("bounds do not cover the active part occurrences")
                except (KeyError, TypeError, ValueError) as exc:
                    raise CadError(CHECKS_NOT_PASSED, f"invalid seated assembly evidence: {exc}") from exc
                del structure
            cache = {}
            for path, digest in expected.items():
                info = self._measure_taps(adapter, path, sorted(walls.get(path, ())), digest)
                # Keep only the wizard evidence. Large part trees, variables and
                # references need not stay in memory across the whole comparison.
                cache[path] = dict(kind=info["kind"], configuration=info.get("configuration"),
                                   source_sha256=info["source_sha256"],
                                   features=[f for f in info["features"] if f["type"] == "HoleWzd"])
                del info
            observations = {name: cache[path] for name, path in files.items()}
            result = compare_selection(request, tap_readbacks=observations, installed_pair=pair,
                                       plate_readbacks={name: cache[path] for name, path in plates.items()})
            if bounds is not None:
                from ..seated_selection import survey_shanks
                seat = result["assessments"][0]["tap_source"].get("direct_seat", {})
                result["seat_assembly"]["shank_survey"] = survey_shanks(pair, seat.get("geometry"), bounds)
            if assembly and assembly.trial and assembly.trial.contact:
                trial = result["seat_trial"]
                response = trial.get("row_response")
                if response and response["status"] != "unsupported_pattern":
                    trial["contact"] = self._row_contact(adapter, s.out, pair, files[first], plates[first], response)
                else:
                    trial["contact"] = dict(status="unverified", reason="verified single row required",
                                            production_release=False)
            if any(_sha256(path) != digest for path, digest in expected.items()):
                raise CadError(CHECKS_NOT_PASSED, "part changed during selection")
            if any(_sha256(path) != digest for path, digest in references.items() if path not in expected):
                raise CadError(CHECKS_NOT_PASSED, "assembly or reference changed during selection")
            return result

    def inspect_existing(self, file: str, hole_check: HoleCheck | None = None, view_layout: bool = False,
                         tap_layout: bool = False, tap_reference: TapReference | None = None) -> dict[str, Any]:
        s = self._session()
        p = self._work_file(file)
        t = self._target(s.target_id)
        rel = p.relative_to(s.work).as_posix()
        with t.lock:
            walls = [h.name for h in hole_check.holes if h.wall_sites] if hole_check else []
            measure = getattr(t.adapter, "inspect_with_hole_walls", None)
            taps = (tap_layout or tap_reference is not None
                    or (hole_check is not None and any(h.tap_layout for h in hole_check.holes)))
            if view_layout:
                layout = getattr(t.adapter, "inspect_with_view_layout", None)
                if hole_check or taps or not layout:
                    raise CadError(CAPABILITY_UNSUPPORTED, "view layout requires a SolidWorks drawing without a part hole check")
                info = layout(p)
                info["view_layout"]["ordinate_review"] = ordinate_review(info["view_layout"])
            elif taps:
                if tap_reference:
                    candidate = resolve_part(tap_reference.part)
                info = self._measure_taps(t.adapter, p, walls)
                if tap_reference:
                    import hashlib

                    comparison = compare_tap_spec(info, tap_reference.configuration, candidate)
                    ref_hash = hashlib.sha256(tap_reference.part.model_dump_json().encode()).hexdigest()
                    info["tap_comparison"] = dict(comparison, source_sha256=info["source_sha256"], reference_sha256=ref_hash)
            else:
                info = measure(p, walls) if walls and measure else t.adapter.inspect(p)
            used = [q for q, deps in self._work_dependencies(t.adapter).items()
                    if any(t.adapter.document_key(ref) == t.adapter.document_key(p) for ref in deps)]
            orig = self._work_origin(t.adapter, p)
            users, notes = self._external_users(t, [Path(orig)]) if orig else ([], [])
            known = self._present_sources(s, t.adapter)
            outside = [u for u in users if u not in known]
        checks = {} if hole_check is None else {"hole_check": check_hole_callouts(info, hole_check)}
        if comparison := density_review(info):
            checks["density_review"] = comparison
        return {"ok": True, "file": rel, **info, **checks, "used_by": [q.relative_to(s.work).as_posix() for q in used],
                "used_by_outside": [str(q) for q in outside[:50]],
                "used_by_outside_count": len(outside),
                "used_by_outside_by_folder": self._by_folder(outside),
                **({"notes": notes} if notes else {}),
                **({"hint": "修改时这些文件会自动复制进工作区一起更新和检查"} if outside else {})}

    # ---------- 跨 CAD 统一原语（cadmcp.primitives） ----------
    def doc_read(self, file: str) -> dict[str, Any]:
        """统一文档模型 + 统一参数表（尺寸/变量/属性一张表，标出能否直接改）。"""
        from ..primitives import document, parameters

        info = self.inspect_existing(file)
        raw = {k: v for k, v in info.items() if k not in ("ok", "file", "used_by", "used_by_outside", "used_by_outside_count",
                                                            "used_by_outside_by_folder", "notes", "hint")}
        doc = document(raw)
        return {"ok": True, "file": info["file"], "document": doc.model_dump(exclude_none=True),
                "parameters": [p.model_dump(exclude_none=True) for p in parameters(doc)],
                "used_by": info["used_by"], "used_by_outside_count": info["used_by_outside_count"]}

    def doc_set(self, file: str, values: dict[str, float | str], dry_run: bool = False,
                save_as: str | None = None) -> dict[str, Any]:
        """按名字改参数：自动判断是尺寸、全局变量还是属性，再走 edit_existing（校验、重建、对比、更新引用）。"""
        from ..primitives import edits_for

        if not values:
            raise CadError(SPEC_INVALID, "values 为空", hint='例：{"L": 200, "D1@草图1": 30, "材料备注": "调质"}')
        s = self._session()
        t = self._target(s.target_id)
        p = self._work_file(file)
        with t.lock:
            info = t.adapter.inspect(p)
        edits, errors = edits_for(info, values)
        if errors:
            raise CadError(PARAM_NOT_FOUND if any(e.startswith("没有参数") for e in errors) else SPEC_INVALID,
                           "；".join(errors), hint="用 cad_doc_read 查看参数表（editable=false 的改驱动它的变量）")
        result = self.edit_existing(file, edits, dry_run, save_as)
        return {**result, "edits": edits}

    def doc_structure(self, file: str) -> dict[str, Any]:
        from ..primitives import document, structure

        s = self._session()
        t = self._target(s.target_id)
        p = self._work_file(file)
        with t.lock:
            doc = document(t.adapter.inspect(p))
        if doc.kind != "assembly":
            raise CadError(SPEC_INVALID, f"{file} 是 {doc.kind}，不是装配")
        rows = structure(doc)
        return {"ok": True, "file": p.relative_to(s.work).as_posix(), "components": rows,
                "unique_parts": len(rows), "total": sum(r["count"] for r in rows)}

    def doc_export(self, file: str, fmt: str, view_dimensions: ViewDimensionCheck | None = None) -> dict[str, Any]:
        s = self._session()
        t = self._target(s.target_id)
        p = self._work_file(file)
        # Dots often separate drawing-number segments. Strip only the CAD extension
        # and an adapter-recognized iteration (e.g. Creo's .prt.17).
        logical, _ = t.adapter.document_version(p.name)
        stem = Path(logical).stem
        out = s.out / f"{stem}.{fmt}"
        with t.lock:
            if view_dimensions is not None:
                export = getattr(t.adapter, "export_with_view_dimensions", None)
                if fmt != "pdf" or not export:
                    raise CadError(CAPABILITY_UNSUPPORTED, "view dimension verification requires SolidWorks PDF export")
                selected = [(v.sheet, v.view) for v in view_dimensions.views]
                models = {v.model: self._work_file(v.model, session=s) for v in view_dimensions.views}
                inputs = {path: _sha256(path) for path in {p, *models.values()}}
                s.out.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=s.out) as temp:
                    staged = Path(temp) / out.name
                    native = export(p, staged, selected)
                    try:
                        checks = verify_view_dimensions(staged, view_dimensions, models, native)
                    except ValueError as exc:
                        raise CadError(CHECKS_NOT_PASSED, f"PDF for {p.name}: {exc}") from exc
                    if any(_sha256(path) != digest for path, digest in inputs.items()):
                        raise CadError(CHECKS_NOT_PASSED, "drawing or referenced model changed during PDF export")
                    checks["sha256"] = _sha256(staged)
                    checks["input_sha256"] = {path.relative_to(s.work.resolve()).as_posix(): digest for path, digest in inputs.items()}
                    staged.replace(out)
                    return {"ok": True, "file": str(out), "pdf_inspection": checks}
            path = t.adapter.export(p, fmt, out)
        return {"ok": True, "file": str(path)}

    def edit_existing(self, file: str, edits: list[dict[str, Any]], dry_run: bool = False,
                      save_as: str | None = None, *, _drawing_weights: dict[Path, str] | None = None,
                      _additional_part_edits: dict[Path, list[dict[str, Any]]] | None = None,
                      _part_datum_edits: dict[Path, tuple[PlacementDatumUpdate, ...]] | None = None,
                      _assembly_edits: dict[Path, tuple[dict[int, Mat], AssemblyPlacementControls, dict[str, float]]] | None = None) -> dict[str, Any]:
        """修改工作区中的现有模型：校验 → 执行并重建 → 对比 → 更新引用它的装配/工程图。
        save_as：另存为新文件（新图号）再改，原件与引用它的文件都不受影响。"""
        import shutil

        from ..edit import check_edits, describe, diff, parse_edits
        s = self._session()
        p = self._work_file(file)
        rel = p.relative_to(s.work).as_posix()
        t = self._target(s.target_id)
        parsed = parse_edits(edits)
        additional = {path: parse_edits(commands) for path, commands in (_additional_part_edits or {}).items()}
        placement_edits = _assembly_edits or {}
        repair_ops = {"reattach_ordinate": ("preview_ordinate_repairs", "ordinate_repairs"),
                      "rebuild_bom_balloon": ("preview_bom_balloon_repairs", "bom_balloon_repairs")}
        drawing_repair = next((e.op for e in parsed if e.op in repair_ops), None)
        repair_plan = []
        if drawing_repair:
            if additional or _part_datum_edits or placement_edits or any(e.op != drawing_repair for e in parsed):
                raise CadError(SPEC_INVALID, f"{drawing_repair} requires a drawing-only edit request")
            preview_method, repair_field = repair_ops[drawing_repair]
            preview = getattr(t.adapter, preview_method, None)
            if preview is None:
                raise CadError(CAPABILITY_UNSUPPORTED, f"{t.adapter.cad} does not support {drawing_repair}")
        with t.lock:
            for source in (p, *additional):
                latest = t.adapter.current_document(source)
                if latest is not None and latest != source:
                    raise CadError(CHECKS_NOT_PASSED, f"{source.name} is an earlier native iteration",
                                   hint=f"请编辑当前工作文件 {latest.relative_to(s.work).as_posix()}")
            before = t.adapter.inspect(p)
            additional_before = {path: t.adapter.inspect(path) for path in additional}
        extra: list[dict[str, Any]] = []
        with t.lock:
            for i, e in enumerate(parsed):
                if e.op == "replace_component":
                    parsed[i], fs = self._resolve_replacement(t, e, before)
                    extra += fs
        findings = check_edits(before, parsed) + extra
        for path, commands in additional.items():
            findings.extend({**finding, "file": path.relative_to(s.work).as_posix()}
                            for finding in check_edits(additional_before[path], commands))
        # 引用文件：按目录规则分为 update（纳入并更新）/ report（只报告）/ frozen（已定版：拒绝直接改）
        # A drawing repair grants no model edits. Only this working drawing
        # and its PDF are written, so no shared-library where-used scan is needed.
        orig = None if save_as or drawing_repair else self._work_origin(t.adapter, p)
        groups: dict[str, list[Path]] = {"update": [], "report": [], "frozen": []}
        if orig:
            with t.lock:
                users, notes = self._external_users(t, [Path(orig)])
            findings += notes
            for u in users:
                groups[self.policy.dependents_mode_for(u)].append(u)
            if len(users) > self.policy.max_import_dependents:
                return {"ok": False, "applied": False, "file": rel, "findings": findings,
                        "error": f"{len(users)} 个文件引用了它（上限 {self.policy.max_import_dependents}）",
                        "hint": "这是大范围共用件：建议走 PDM 变更流程；或调高 policy.max_import_dependents"}
            if groups["frozen"]:
                findings.append({"rule": "E017", "severity": "error", "target": rel,
                                 "message": f"{len(groups['frozen'])} 个已定版文件引用此零件（"
                                            + "、".join(f"{k} {v}" for k, v in self._by_folder(groups["frozen"]).items())
                                            + "），直接修改会改变已定版图纸",
                                 "hint": "用 save_as 另存为新图号后修改，再在本项目装配中 replace_component 换成新件"})
            if groups["report"]:
                findings.append({"rule": "E018", "severity": "warning", "target": rel,
                                 "message": f"{len(groups['report'])} 个引用文件按策略只报告、不更新（"
                                            + "、".join(f"{k} {v}" for k, v in self._by_folder(groups["report"]).items())
                                            + "）；回写后它们打开时会读到新零件，未经检查",
                                 "hint": "通知相关项目负责人复核；或用 save_as 另存新图号"})
        summ = rules.summarize(findings)
        dep = {k: {"count": len(v), "by_folder": self._by_folder(v), "files": [str(x) for x in v[:50]]}
               for k, v in groups.items() if v}
        if drawing_repair and summ["passed"]:
            with t.lock:
                repair_plan = preview(p, parsed)
                if any(not Path(row["reference"]).is_relative_to(s.work) for row in repair_plan):
                    raise CadError(CHECKS_NOT_PASSED, "drawing repair requires its referenced model in the workspace",
                                   hint="用 cad_change_begin 将图纸和关联模型一并导入工作区")
        save_copy = None
        if save_as and temporary_name(save_as):
            raise CadError(SPEC_INVALID, f"save_as {save_as!r}: 不能用系统或 CAD 当作临时文件的名字")
        if save_as and summ["passed"]:
            np_ = (s.work / save_as).resolve()
            logical, _ = t.adapter.document_version(p.name)
            new_logical, new_iteration = t.adapter.document_version(np_.name)
            ext = Path(logical).suffix.casefold()
            if s.work.resolve() not in np_.parents or Path(new_logical).suffix.casefold() != ext or new_iteration:
                raise CadError(SPEC_INVALID, f"save_as {save_as!r}: must be a {ext} file name inside the workspace")
            save_copy = np_
        preview_plan = {}
        if dry_run and summ["passed"]:
            with t.lock:
                if save_copy is not None and t.adapter.current_document(save_copy) is not None:
                    raise CadError(SPEC_INVALID, f"save_as {save_as!r} already exists", hint="换一个新文件名（新图号）")
                planned_imports = []
                if groups["update"]:
                    known = self._present_sources(s, t.adapter)
                    planned_imports = [path for path in groups["update"] if path not in known]
                workspace_users = []
                if not save_as and not drawing_repair:
                    workspace_users = self._refresh_order(p, self._work_dependencies(t.adapter), also=additional, include=placement_edits)
            preview_plan = {"planned_refresh": [path.relative_to(s.work).as_posix() for path in workspace_users],
                            "planned_imports": [str(path) for path in planned_imports[:50]],
                            "planned_import_count": len(planned_imports),
                            "planned_placeholders": [{"instance": e.instance, "source": e.source} for e in parsed
                                                     if e.op == "replace_component" and e.file is None],
                            **({"destination": save_copy.relative_to(s.work).as_posix()} if save_copy is not None else {})}
        if not summ["passed"] or dry_run:
            return {"ok": summ["passed"], "applied": False, "file": rel, "findings": findings,
                    **preview_plan,
                    **({repair_field: repair_plan} if repair_plan else {}),
                    **({"dependents": dep} if dep else {}),
                    **({"hint": "修正 error 后重试；dry_run=false 才会执行"} if not summ["passed"] else {})}
        refreshed = []
        assembly_verification = {}
        with t.lock, ExitStack() as restore_preparation:
            adapter = t.adapter
            if save_copy is not None and adapter.current_document(save_copy) is not None:
                raise CadError(SPEC_INVALID, f"save_as {save_as!r} already exists", hint="换一个新文件名（新图号）")
            prior_ordinates = []
            if drawing_repair == "reattach_ordinate" and adapter.delivers_drawing_pdf:
                receipt = self._native_pdf_receipts(s, adapter).get(adapter.document_key(p), {})
                if receipt.get("pdf_inspection", {}).get("ordinate_print_checks"):
                    source_inputs = self._prepare_native_readback(s, adapter, p)
                    prior_ordinates = self._matching_ordinate_checks(receipt, source_inputs)
            known = self._present_sources(s, adapter)
            import_sources = [u for u in groups["update"] if u not in known]
            n = self._checkpoint(s, f"before edit {rel}")
            needs_placeholder = any(e.op == "replace_component" and e.file is None for e in parsed)
            if import_sources or needs_placeholder or save_copy is not None:
                def rollback_preparation() -> None:
                    try:
                        graph = self._work_dependencies(adapter)
                        files = list(reversed(tuple(TopologicalSorter(graph).static_order())))
                    except (CadError, CycleError):
                        order = {adapter.ext[kind].casefold(): i for i, kind in enumerate(("drawing", "assembly", "part"))}
                        files = sorted(adapter.native_documents(s.work), key=lambda file: order.get(
                            Path(adapter.document_version(file.name)[0]).suffix.casefold(), len(order)))
                    self._restore_checkpoint(s, t, n, files)

                restore_preparation.callback(rollback_preparation)
            made = {}
            for i, e in enumerate(parsed):
                if e.op == "replace_component" and e.file is None:
                    _, replacement = self._placeholder(t, e.source[4:], s.work, made)
                    parsed[i] = e.model_copy(update={"file": str(replacement)})
            imported = self._import_users(t, import_sources)
            if save_copy is not None:
                save_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, save_copy)
                p, rel = save_copy, save_copy.relative_to(s.work).as_posix()
            previous = rel
            registered = {adapter.document_key(model.file): model for model in self.models[s.id].values()}
            dependencies = self._work_dependencies(adapter)
            edits_by_file = {p: parsed, **additional}
            order = [] if drawing_repair else self._refresh_order(p, dependencies, also=additional, include=placement_edits)
            restore_paths = list(dict.fromkeys([*reversed(order), *edits_by_file, *(s.work / rel for rel in imported), *made.values()]))
            previous_proofs = {adapter.document_key(s.work / relative): (relative, record)
                               for relative, record in s.verified_native_edits.items()}
            for owner in order:
                if (prior := previous_proofs.get(adapter.document_key(owner))) is not None:
                    self._validate_saved_native_edit(adapter, s.work / prior[0], prior[1])
            accepted_native_edits = {}

            def is_assembly(path):
                logical = adapter.document_version(path.name)[0]
                return Path(logical).suffix.casefold() == adapter.ext["assembly"].casefold()

            geometry_edit = bool(placement_edits) or any(e.op in {"set_dimension", "set_variable", "suppress", "replace_component"}
                                                       for commands in edits_by_file.values() for e in commands)
            assemblies = [q for q in (*edits_by_file, *order) if is_assembly(q)] if geometry_edit and adapter.verifies_native_edit_interference else []
            editable_owner = p if is_assembly(p) and any(e.op in {"suppress", "replace_component"} for e in parsed) else None
            original_library = (None if drawing_repair == "reattach_ordinate"
                                else self._baseline_external_inputs(adapter, (*edits_by_file, *order), dependencies))
            original_interferences = {}
            input_order = []
            source_keys = set()
            if assemblies and adapter.capabilities().get("interference.exact", "none") != "none":
                scope = {*edits_by_file, *order}
                for assembly in assemblies:
                    scope.update(self._reference_closure(assembly, dependencies))
                try:
                    input_order = list(TopologicalSorter({q: dependencies.get(q, set()) & scope for q in sorted(scope)}).static_order())
                except CycleError as exc:
                    raise CadError(CHECKS_NOT_PASSED, "native references form a cycle in the interference check", native_code=str(exc)) from exc
                scope_keys = {adapter.document_key(path) for path in scope}
                source_keys = {adapter.document_key(Path(source)) for relative, source in s.source_paths.items()
                               if adapter.document_key(s.work / relative) in scope_keys}
                release_order = list(reversed(input_order))
                adapter.prepare_edit_measurement(release_order)
                try:
                    original_interferences = {q: self._measure_existing_assembly(adapter, s, q, source_keys, ()) for q in assemblies}
                    if original_library is not None:
                        for assembly, (proof, _) in original_interferences.items():
                            owners = {assembly} | self._reference_closure(assembly, dependencies)
                            self._verify_measured_external_inputs(proof, original_library, owners)
                finally:
                    adapter.unload_generated(release_order)
                order.sort(key=lambda q: not is_assembly(q))
            elif assemblies:
                findings.append({"rule": "E020", "severity": "warning", "target": rel,
                                 "message": "当前 CAD 节点未测量受影响装配的实体干涉",
                                 "hint": "使用支持原生实体干涉的 Creo Toolkit 节点进行验证"})
            original_sheets = {
                q: adapter.drawing_pdf_sheets(q) for q in order
                if adapter.delivers_drawing_pdf
                and Path(adapter.document_version(q.name)[0]).suffix.casefold() == adapter.ext["drawing"].casefold()
            }
            original_annotations = {q: items for q in original_sheets
                                    if (items := adapter.drawing_annotation_references(q)) is not None}
            if drawing_repair and adapter.delivers_drawing_pdf:
                original_sheets[p] = adapter.drawing_pdf_sheets(p)
            if original_library is not None:
                self._verify_external_snapshot(original_library.snapshot)
            original_digests = {source: _sha256(source) for source in edits_by_file}
            restore_preparation.pop_all()

            def current_file_matches(path, digest):
                try:
                    return adapter.current_document(path) == path and _sha256(path) == digest
                except FileNotFoundError:
                    return False

            def restore_saved_edit(check, failure, paths):
                message = failure.message if isinstance(failure, CadError) else str(failure)
                try:
                    self._restore_checkpoint(s, t, n, paths)
                except Exception as restore_error:
                    raise CadError(NATIVE_ERROR, f"{check} failed for {p.name}: {message}. "
                                                f"Checkpoint {n} restoration failed: {restore_error}") from restore_error
                s.log("edit_existing", {"file": previous, "edits": edits}, {"saved_edit_error": message, "rolled_back_to": n})

            def roots_changed():
                return (save_copy is not None or bool(imported or made)
                        or any(not current_file_matches(source, digest) for source, digest in original_digests.items()))

            saved_models, saved_edits = {}, {}
            for source, commands in edits_by_file.items():
                try:
                    adapter.prepare_edit_save(source, list(reversed(order)))
                    datums = (_part_datum_edits or {}).get(source, ())
                    digest_key = "part_datum_sha256"
                    if source in placement_edits:
                        result = adapter.move_assembly(source, *placement_edits[source], [])
                        res = {"regen": result, "after": result.pop("after", None), "native_file": result.get("native_file")}
                        datums = tuple(placement_edits[source][1].datums.values())
                        digest_key = "placement_sha256"
                    elif datums:
                        res = adapter.apply_edits(source, commands, datum_updates=datums)
                    else:
                        res = adapter.apply_edits(source, commands)
                    regen = res["regen"]
                    if regen["status"] != "errors":
                        written = self._written_work_file(adapter, source, res)
                        proof = self._datum_edit_proof(res, datums, digest_key)
                        if proof is not None:
                            res["saved_edit_verification"] = proof
                        if proof is not None and not current_file_matches(written, proof["sha256"]):
                            raise CadError(CHECKS_NOT_PASSED, f"{written.name} changed after saved edit readback")
                        logical = Path(adapter.document_version(written.name)[0])
                        if proof is not None and logical.suffix.casefold() in {adapter.ext[kind].casefold() for kind in ("part", "assembly")}:
                            key = adapter.document_key(source)
                            prior = previous_proofs.get(key)
                            accepted_native_edits[key] = (written, self._preserve_saved_controls(adapter, written, prior[1] if prior else None, proof))
                except Exception as exc:
                    if roots_changed():
                        restore_saved_edit("Native save or readback", exc, restore_paths)
                        raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after save or readback failed for {source.name}",
                                       hint=(exc.hint or exc.message) if isinstance(exc, CadError) else str(exc)) from exc
                    raise
                if regen["status"] == "errors":
                    if roots_changed():
                        restore_saved_edit("Native regeneration", regen.get("errors"), restore_paths)
                    requested = edits if source == p else [edit.model_dump() for edit in commands]
                    s.log("edit_existing", {"file": source.relative_to(s.work).as_posix(), "edits": requested}, {"regen": regen})
                    return {"ok": False, "applied": False, "file": source.relative_to(s.work).as_posix(), "regen": regen, "findings": findings,
                            "hint": "CAD 重建失败，已保留原工作文件。调整数值后重试"}
                saved_models[source] = written
                saved_edits[source] = res
                if model := registered.get(adapter.document_key(source)):
                    model.file = written
                    if adapter.tracks_native_specs:
                        model.edited_outside_spec = True
            written, res = saved_models[p], saved_edits[p]
            regen, proof = res["regen"], res.get("saved_edit_verification")
            rel = written.relative_to(s.work).as_posix()
            d = diff(before, res["after"])
            refreshed_inputs = {source: {source} for source in saved_models}
            failed = set()
            pending_pdfs = []
            repair_pdf = None
            if drawing_repair:
                d[repair_field] = proof[repair_field]
                if p in original_sheets:
                    repair_pdf = {"file": rel}
                    pending_pdfs.append((p, written, written.with_suffix(".pdf"), (), repair_pdf))
                    refreshed.append(repair_pdf)

            def verify_assembly(original, saved, error=None):
                if original not in original_interferences:
                    return
                try:
                    if error is not None:
                        raise CadError(NATIVE_ERROR, f"assembly regeneration failed: {error}")
                    baseline, volumes = original_interferences[original]
                    expected = {doc: digest for path, digest in baseline["references"].items() if (doc := Path(path)) not in saved_models}
                    changed = {saved_models[doc] for path in baseline["references"] if (doc := Path(path)) in saved_models}
                    expected_files = expected.keys() | changed
                    preload = tuple(saved_models.get(doc, doc) for doc in input_order
                                    if saved_models.get(doc, doc) in expected_files)
                    after, measured = self._measure_existing_assembly(adapter, s, saved, source_keys, preload)
                    refs = {Path(path): digest for path, digest in after["references"].items()}
                    if (not is_assembly(p) or placement_edits) and refs.keys() != expected_files:
                        raise CadError(CHECKS_NOT_PASSED, f"{saved.name} measured unexpected native references")
                    if any(refs[path] != expected[path] for path in refs.keys() & expected.keys()):
                        raise CadError(CHECKS_NOT_PASSED, f"{saved.name} measured a changed reference outside the revision")
                    if after["sha256"] != change_digests[saved] or any(refs[ref] != change_digests[ref] for ref in refs.keys() & changed):
                        raise CadError(CHECKS_NOT_PASSED, f"{saved.name} measured a working reference changed after its save")
                    if original_library is not None:
                        owners = {original} | self._reference_closure(original, dependencies)
                        current = self._work_external_inputs(adapter, owners, dependencies, saved_models, preload)
                        self._verify_work_external_inputs(original_library, current, editable_owner)
                        self._verify_measured_external_inputs(after, current, owners)
                    verify_interferences(saved.name, volumes, measured)
                    assembly_verification[saved.relative_to(s.work).as_posix()] = {"before": baseline, "after": after}
                except Exception as exc:
                    message = exc.message if isinstance(exc, CadError) else str(exc)
                    measured_paths = list(dict.fromkeys([*reversed(input_order), *restore_paths]))
                    try:
                        self._restore_checkpoint(s, t, n, measured_paths)
                    except Exception as restore_error:
                        raise CadError(NATIVE_ERROR, f"Assembly check failed for {saved.name}: {message}. "
                                                    f"Checkpoint {n} restoration failed: {restore_error}") from restore_error
                    s.log("edit_existing", {"file": previous, "edits": edits}, {"interference_error": message, "rolled_back_to": n})
                    raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after assembly check failed for {saved.name}: {message}",
                                   hint=exc.hint if isinstance(exc, CadError) else None) from exc

            change_digests = {path: _sha256(path) for path in saved_models.values()} if original_interferences else {}
            verify_assembly(p, written)
            for q in order:
                logical = Path(adapter.document_version(q.name)[0])
                kind = logical.suffix.casefold()
                deliver_pdf = q in original_sheets
                blocked = dependencies[q] & failed
                upstream = {model for ref in dependencies[q] for model in refreshed_inputs.get(ref, ())}
                result_path = q
                try:
                    if blocked:
                        raise CadError(NATIVE_ERROR, f"upstream regeneration failed: {[p.name for p in sorted(blocked)]}")
                    preload = [saved for model, saved in saved_models.items() if model in upstream]
                    if deliver_pdf:
                        options = {"expected_annotations": original_annotations[q]} if q in original_annotations else {}
                        if _drawing_weights is not None and q in _drawing_weights:
                            options["drawing_weight"] = _drawing_weights[q]
                        if (geometry_edit and adapter.cad == "solidworks" and adapter.document_key(q) not in registered
                                and not any(adapter.document_key(path) in registered for path in upstream)):
                            options["accept_native_ordinates"] = True
                        r = adapter.refresh(q, preload=preload, defer_pdf=True, **options)
                    elif q in placement_edits:
                        r = adapter.move_assembly(q, *placement_edits[q], preload)
                        r.pop("after", None)
                    else:
                        r = adapter.refresh(q, preload=preload)
                    if r["status"] != "errors":
                        result_path = self._written_work_file(adapter, q, r)
                        if model := registered.get(adapter.document_key(q)):
                            model.file = result_path
                        refreshed_inputs[q] = upstream | {q}
                        if deliver_pdf or kind == adapter.ext["assembly"].casefold():
                            saved_models[q] = result_path
                except CadError as exc:
                    r = {"status": "errors", "errors": [exc.message]}
                if r.get("plate_ordinate_refresh_failed"):
                    failure = " | ".join(r["errors"])
                    restore_saved_edit("Native plate drawing check", failure, restore_paths)
                    raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after the plate drawing check for {q.name}",
                                   hint=failure)
                key = adapter.document_key(q)
                prior = previous_proofs.get(key)
                if r["status"] != "errors" and (prior is not None or (q in placement_edits and placement_edits[q][1].datums)):
                    try:
                        datums = tuple(placement_edits[q][1].datums.values()) if q in placement_edits else ()
                        proof = self._datum_edit_proof({"regen": r}, datums, "placement_sha256")
                        accepted_native_edits[key] = (result_path, self._preserve_saved_controls(adapter, result_path,
                                                                                                prior[1] if prior else None, proof))
                    except Exception as exc:
                        restore_saved_edit("Earlier native edit verification", exc, restore_paths)
                        raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after {result_path.name} lost a previously verified control",
                                       hint=(exc.hint or exc.message) if isinstance(exc, CadError) else str(exc)) from exc
                if q in original_interferences:
                    if r["status"] == "errors":
                        verify_assembly(q, result_path, r["errors"])
                    change_digests[result_path] = _sha256(result_path)
                    verify_assembly(q, result_path)
                qr = result_path.relative_to(s.work).as_posix()
                refreshed.append({**r, "file": qr,
                                  **({"previous_file": q.relative_to(s.work).as_posix()} if result_path != q else {})})
                if r["status"] == "errors":
                    failed.add(q)
                    if not r.get("dangling"):
                        findings.append({"rule": "E011", "severity": "error", "target": qr,
                                         "message": f"{qr} 更新失败：{r.get('errors')}"})
                if r.get("dangling"):
                    findings.append({"rule": "E010", "severity": "error", "target": qr,
                                     "message": f"{qr} 有 {r['dangling']} 个标注缺失或丢失关联",
                                     **({"annotations": r["dangling_details"]} if r.get("dangling_details") else {}),
                                     "hint": "在图上删除或重新标注；或撤销压缩（cad_change_rollback 到修改前检查点）"})
                if deliver_pdf and r["status"] != "errors" and not r.get("dangling"):
                    model = registered.get(adapter.document_key(q))
                    pdf_name = f"{model.name if model else logical.stem}.pdf"
                    pending_pdfs.append((q, result_path, result_path.parent / pdf_name, tuple(preload), refreshed[-1]))

            if original_library is not None and original_library.direct and rules.summarize(findings)["passed"]:
                try:
                    current = self._work_external_inputs(adapter, original_library.direct.keys(), dependencies, saved_models)
                    self._verify_work_external_inputs(original_library, current, editable_owner)
                except Exception as exc:
                    message = exc.message if isinstance(exc, CadError) else str(exc)
                    try:
                        self._restore_checkpoint(s, t, n, restore_paths)
                    except Exception as restore_error:
                        raise CadError(NATIVE_ERROR, f"External reference check failed: {message}. "
                                                    f"Checkpoint {n} restoration failed: {restore_error}") from restore_error
                    s.log("edit_existing", {"file": previous, "edits": edits},
                          {"external_reference_error": message, "rolled_back_to": n})
                    raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after external reference check failed: {message}",
                                   hint=exc.hint if isinstance(exc, CadError) else None) from exc

            if pending_pdfs and rules.summarize(findings)["passed"]:
                for original, drawing, pdf, preload, refresh in pending_pdfs:
                    try:
                        inputs = self._working_native_inputs(adapter, original, dependencies, saved_models, preload, original_library,
                                                             editable_owner=editable_owner)
                        if original in original_annotations:
                            saved_annotations = adapter.verify_drawing_annotation_references(drawing, preload, original_annotations[original])
                            if saved_annotations["dangling"]:
                                raise CadError(CHECKS_NOT_PASSED, f"saved drawing lost annotation references in {drawing.name}",
                                               hint=str(saved_annotations["dangling_details"]))
                            refresh["annotation_references_verified_after_save"] = True
                            refresh["annotation_targets_verified_after_save"] = saved_annotations["annotation_targets_verified"]
                        expected = original_sheets[original]
                        if expected is not None:
                            actual = adapter.drawing_pdf_sheets(drawing)
                            if actual is None or len(actual) != len(expected):
                                raise ValueError(f"Native drawing sheet count changed from {len(expected)} to "
                                                 f"{len(actual) if actual is not None else 'unknown'}")
                            for page, (before_size, after_size) in enumerate(zip(expected, actual), start=1):
                                if before_size is not None and (after_size is None or math.dist(before_size, after_size) > 0.02):
                                    raise ValueError(f"Native drawing paper size changed on sheet {page}: {before_size} to {after_size} mm")
                        evidence = self._export_work_pdf(adapter, drawing, pdf, preload, inputs, expected_sheets=expected)
                        if refresh is repair_pdf and drawing_repair == "reattach_ordinate":
                            checks = inspect_ordinate_repair_print(pdf, proof[repair_field])
                            bad = [row for row in checks if row["status"] == "mismatch"]
                            if bad:
                                raise CadError(CHECKS_NOT_PASSED, "printed ordinate text differs from the repaired dimension",
                                               details={"ordinate_print_checks": bad})
                            changed = {(row["sheet"], row["view"], row["name"]) for row in checks}
                            retained = [row for row in prior_ordinates
                                        if (row["sheet"], row["view"], row["name"]) not in changed]
                            evidence["ordinate_print_checks"] = verify_ordinate_print_replay(pdf, retained) + checks
                        pdf_digest = _sha256(pdf)
                        adapter.unload_generated([drawing])
                    except Exception as exc:
                        message = exc.message if isinstance(exc, CadError) else str(exc)
                        try:
                            self._restore_checkpoint(s, t, n, restore_paths)
                        except Exception as restore_error:
                            raise CadError(NATIVE_ERROR, f"PDF export failed for {drawing.name}: {message}. "
                                                        f"Checkpoint {n} restoration failed: {restore_error}") from restore_error
                        s.log("edit_existing", {"file": previous, "edits": edits}, {"pdf_error": message, "rolled_back_to": n})
                        raise CadError(NATIVE_ERROR, f"Native edit rolled back after PDF export failed for {drawing.name}: {message}",
                                       hint=exc.hint if isinstance(exc, CadError) else None,
                                       details=exc.details if isinstance(exc, CadError) else None) from exc
                    refresh["exports"] = [str(pdf)]
                    refresh["pdf_inspection"] = {**evidence, "sha256": pdf_digest}
                    refresh["pdf_native_sha256"] = inputs.native_sha256
                    refresh["pdf_external_sha256"] = inputs.external.manifest()["external_native_sha256"]
            for source, saved in saved_edits.items():
                path = saved_models[source]
                if (receipt := saved.get("saved_edit_verification")) is not None and not current_file_matches(path, receipt["sha256"]):
                    error = CadError(CHECKS_NOT_PASSED, f"{path.name} changed while updating dependent documents")
                    restore_saved_edit("Saved edit verification", error, restore_paths)
                    raise CadError(CHECKS_NOT_PASSED, f"Native edit rolled back after saved file changed for {path.name}",
                                   hint=error.message) from error
            for current, record in accepted_native_edits.values():
                try:
                    self._validate_saved_native_edit(adapter, current, record)
                except CadError as exc:
                    restore_saved_edit("Saved native edit verification", exc, restore_paths)
                    raise
            for key, (current, record) in accepted_native_edits.items():
                if key in previous_proofs:
                    s.verified_native_edits.pop(previous_proofs[key][0], None)
                s.verified_native_edits[current.relative_to(s.work).as_posix()] = record
            rec = {"file": rel, **({"previous_file": previous, "native_file": str(written)} if rel != previous else {}),
                   "edits": [e.model_dump() for e in parsed], "diff": d, "regen": regen,
                   "refreshed": refreshed, "imported_dependents": imported[:50], "imported_count": len(imported),
                   **({"saved_edit_verification": proof} if proof is not None else {}),
                   **({"drawing_repair_pdf": repair_pdf} if repair_pdf else {}),
                   **({"assembly_verification": assembly_verification} if assembly_verification else {}),
                   "imported_by_folder": self._by_folder([Path(s.source_paths[x]) for x in imported]),
                   "findings": findings, "description": describe(rel, d), "checkpoint": n}
            if additional:
                rec["additional_part_edits"] = {source.relative_to(s.work).as_posix(): {
                    "file": saved_models[source].relative_to(s.work).as_posix(), "regen": saved_edits[source]["regen"],
                    "edits": [edit.model_dump() for edit in commands], "diff": diff(additional_before[source], saved_edits[source]["after"]),
                } for source, commands in additional.items()}
                rec["description"] = "；".join([rec["description"], *(describe(row["file"], row["diff"]) for row in rec["additional_part_edits"].values())])
            if save_as:
                rec["saved_as"] = rel
            s.edits.append(rec)
            s.log("edit_existing", {"file": rel, "edits": edits}, {"diff": d, "refreshed": [r["file"] for r in refreshed]})
        return {"ok": True, "applied": True, **{k: v for k, v in rec.items() if k != "checkpoint"},
                "rollback_to": n, "rules": rules.summarize(findings), **({"dependents": dep} if dep else {}),
                **({"hint": f"已另存为 {rel}"} if save_as and drawing_repair else
                   {"hint": f"已另存为 {rel}：用 set_property 改图号，并在需要的装配中 replace_component 换成新件"}
                   if save_as else {})}

    def _resolve_replacement(self, t: Target, e, before: dict[str, Any]):
        """Resolve existing replacement files and validate library interfaces before generating any models."""
        from ..edit import interface_check
        e = e.model_copy(update={"file": None, "code": None, "mass_kg": None})  # 平台内部字段，不收调用方的值
        comp = next((c for c in before.get("components", []) if c["instance"] == e.instance), None)
        if comp is None:
            return e, []
        if e.source.startswith("lib:"):
            ref = e.source[4:]
            code = ref.partition("?")[0]
            if code not in self.library.items:
                raise CadError(DOC_NOT_FOUND, f"library item {code!r} not found", hint="用 cad_search_library 查询可用编码")
            path = t.adapter.library_path(code)
            new_item = self.library.items[code]
            lp = self.library.get(ref)
            new_refs, mass = list(lp.references), lp.mass_kg
        else:
            path = self._work_file(e.source)
            code, mass = None, None
            new_item = self.library.items.get(path.stem)
            new_refs = t.adapter.inspect(path).get("references", [])
        old_code = comp.get("code") or Path(comp.get("file", "")).stem
        fs = interface_check(e.instance, self.library.items.get(old_code), new_item, before.get("mates", []), new_refs)
        return e.model_copy(update={"file": str(path) if path is not None else None, "code": code, "mass_kg": mass}), fs

    def writeback(self, confirm: bool = False) -> dict[str, Any]:
        """把已发布版本中改过的源文件回写到原位置（先备份原文件；原文件在此期间被别人改过则不覆盖）。"""
        import os
        import shutil
        from tempfile import TemporaryDirectory

        s = self._session()
        if not s.committed:
            raise CadError(POLICY_DENIED, "commit the change first (cad_change_commit)", hint="回写只针对已发布的版本")
        rel_dir = Path(s.committed)
        self._verify_external_snapshot(s.release_external_snapshot)
        plan, new_files = [], []
        target = self._target(s.target_id)
        adapter = target.adapter
        model_exts = {e.lower() for e in adapter.ext.values()}
        companion_hashes = {row["drawing_pdf"]["file"]: row["drawing_pdf"]["sha256"]
                            for row in s.release_references.values() if "drawing_pdf" in row}
        hashes = {**s.release_native_sha256, **companion_hashes}
        for rel, digest in hashes.items():
            q = rel_dir / rel
            if q.resolve() != q or not q.is_file() or _sha256(q) != digest:
                raise CadError(CHECKS_NOT_PASSED, f"released file {rel} changed after release preparation")
        omitted_pdfs = sorted(companion_hashes.keys() - s.source_paths.keys())
        original_iterations = {}
        for rel in sorted(s.source_paths):
            path = s.work / rel
            name, iteration = adapter.document_version(path.name)
            if Path(name).suffix.casefold() in model_exts:
                key = adapter.document_key(path)
                if key not in original_iterations or original_iterations[key][0] < iteration:
                    original_iterations[key] = (iteration, rel)

        for q in sorted(rel_dir.rglob("*"), key=lambda q: q.as_posix()):
            if not q.is_file() or q.name == "change_report.json" or "_writeback_backup" in q.parts:
                continue
            rel = q.relative_to(rel_dir).as_posix()
            logical, iteration = adapter.document_version(q.name)
            is_native = Path(logical).suffix.casefold() in model_exts
            if is_native and rel not in s.release_native_sha256:
                continue  # Historical iterations are retained in the archive only.
            digest = None
            prepared = s.release_references.get(rel, {})
            if prepared.get("rewritten") or prepared.get("revision_stamped"):
                if not prepared.get("revision_stamped"):
                    digest = prepared["work_sha256"][:16]
            item = {"file": rel}
            if rel not in s.source_paths:
                previous = original_iterations.get(adapter.document_key(s.work / rel)) if is_native else None
                if previous is not None and iteration > previous[0]:
                    base_rel = previous[1]
                    origin = Path(s.source_paths[base_rel])
                    dest = origin.with_name(q.name)
                    item.update(to=str(dest), new=True, previous_file=base_rel)
                elif q.suffix.lower() in model_exts:
                    new_files.append(rel)
                    continue
                else:
                    continue
            else:
                if (digest or hashes.get(rel, "")[:16] or _sha(q)) == s.work_baselines.get(rel, s.source_hashes[rel]):
                    continue
                base_rel = rel
                origin = dest = Path(s.source_paths[rel])
                item["to"] = str(dest)
            try:
                self.policy.check_writeback(dest)
            except CadError as e:
                item.update(status="denied", reason=e.message, hint=e.hint)
                plan.append(item)
                continue
            if not origin.is_file():
                item.update(status="conflict", reason="原文件已被移动或删除")
            elif _sha(origin) != s.source_hashes[base_rel]:
                item.update(status="conflict", reason="原文件在本次修改期间被别人改过，不覆盖",
                            hint="重新 cad_change_begin 基于最新文件修改")
            elif "previous_file" in item and (dest.exists() or adapter.current_document(origin) != origin):
                item.update(status="conflict", reason="原目录已出现更新的 Creo 文件迭代，不覆盖",
                            hint="重新 cad_change_begin 基于最新文件修改")
            elif not os.access(origin, os.W_OK):
                item.update(status="readonly", reason="原文件只读", hint="在 PDM 中检出（Check Out）后重试")
            else:
                item["status"] = "ready"
            plan.append(item)
        # 新模型文件（替换进来的件、占位件）：被回写的装配会引用它们，一起复制到原目录（不覆盖同名文件）
        if plan and new_files and s.source_paths:
            k, v = next(iter(s.source_paths.items()))
            root = Path(v).parents[len(Path(k).parts) - 1]
            for rel in new_files:
                dest = root / rel
                item = {"file": rel, "to": str(dest), "new": True}
                try:
                    self.policy.check_writeback(dest)
                    item["status"] = "conflict" if dest.exists() else "ready"
                    if dest.exists():
                        item["reason"] = "原目录已有同名文件，不覆盖"
                except CadError as e:
                    item.update(status="denied", reason=e.message, hint=e.hint)
                plan.append(item)
            new_files = []
        blocked = [i["file"] for i in plan if i["status"] != "ready"]
        if confirm and blocked:  # 全部可写才执行，避免原位置出现"新图配旧零件"
            s.log("writeback", {"files": [i["file"] for i in plan]}, {"blocked": blocked})
            return {"ok": False, "confirmed": True, "written": False, "files": plan, "blocked_by": blocked,
                    "new_files_not_written": [*new_files, *omitted_pdfs],
                    "note": "有文件不能回写，为保持一致一个都没有写；处理后重试"}
        if confirm and plan:
            destinations = {rel: Path(source) for rel, source in s.source_paths.items()}
            destinations.update({i["file"]: Path(i["to"]) for i in plan})
            with TemporaryDirectory(prefix="writeback-", dir=s.out) as directory, target.lock:
                staged = Path(directory)
                by_path = {root / rel: dest for rel, dest in destinations.items() for root in (s.work, rel_dir, staged)}
                for item in plan:
                    prepared = staged / item["file"]
                    prepared.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(rel_dir / item["file"], prepared)
                    if item["file"] in hashes and _sha256(prepared) != hashes[item["file"]]:
                        raise CadError(CHECKS_NOT_PASSED, f"released file {item['file']} changed during writeback preparation")
                for item in plan:
                    item["retargeted"] = target.adapter.retarget(staged / item["file"], {}, by_path=by_path)

                def verify_destination(item):
                    orig = Path(item["to"])
                    if previous := item.get("previous_file"):
                        origin = Path(s.source_paths[previous])
                        current = (not orig.exists() and adapter.current_document(origin) == origin and os.access(origin, os.W_OK)
                                   and _sha(origin) == s.source_hashes[previous])
                    elif item.get("new"):
                        current = not orig.exists()
                    else:
                        current = orig.is_file() and os.access(orig, os.W_OK) and _sha(orig) == s.source_hashes[item["file"]]
                    if not current:
                        raise CadError(POLICY_DENIED, f"writeback destination changed during preparation: {orig}",
                                       hint="重新检查回写计划后重试")

                with ExitStack() as temp:
                    operations = []
                    for item in sorted(plan, key=lambda row: row["file"] in companion_hashes):
                        verify_destination(item)
                        orig = Path(item["to"])
                        orig.parent.mkdir(parents=True, exist_ok=True)
                        adjacent = Path(temp.enter_context(TemporaryDirectory(prefix=".cadmcp-writeback-", dir=orig.parent)))
                        payload = adjacent / "new"
                        shutil.copy2(staged / item["file"], payload)
                        original = None
                        if not item.get("new"):
                            original = adjacent / "original"
                            shutil.copy2(orig, original)
                            if _sha(original) != s.source_hashes[item["file"]]:
                                raise CadError(POLICY_DENIED, f"writeback destination changed while backing up {orig}")
                            bak = rel_dir / "_writeback_backup" / item["file"]
                            bak.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(original, bak)
                            item["backup"] = str(bak)
                        operations.append((item, orig, payload, _sha256(payload), original))

                    applied = []
                    try:
                        for item, orig, payload, digest, original in operations:
                            verify_destination(item)
                            if original is not None:
                                payload.replace(orig)
                            elif os.name == "nt":
                                payload.rename(orig)  # Windows rename fails if the new iteration already exists.
                            else:
                                os.link(payload, orig)  # Same filesystem, with exclusive creation.
                            applied.append((orig, digest, original))
                            if _sha256(orig) != digest:
                                raise OSError(f"verification failed for {orig}")
                            item["status"] = "written"
                        self._verify_external_snapshot(s.release_external_snapshot)
                    except (OSError, CadError) as exc:
                        failed = []
                        for orig, digest, original in reversed(applied):
                            try:
                                if _sha256(orig) != digest:
                                    raise OSError(f"{orig} changed after writeback")
                                if original is None:
                                    orig.unlink()
                                else:
                                    original.replace(orig)
                            except OSError:
                                failed.append(str(orig))
                        if failed:
                            raise CadError(NATIVE_ERROR, f"writeback failed and could not restore {failed}: {exc}") from exc
                        raise CadError(NATIVE_ERROR, f"writeback rolled back after a file could not be installed: {exc}") from exc
            s.log("writeback", {"files": [i["file"] for i in plan]}, {"result": plan})
        return {"ok": all(i["status"] in ("ready", "written") for i in plan), "confirmed": confirm, "files": plan,
                "new_files_not_written": [*new_files, *omitted_pdfs],
                "note": ("确认无误后用 confirm=true 执行回写" if not confirm else "已回写；PDM 中请检入（Check In）")
                if plan else "没有需要回写的已修改源文件"}

    def open_existing(self, path: str, write: bool = False, native_readback: bool = False) -> dict[str, Any]:
        p = Path(path).resolve()
        self.policy.check_read(p)
        t = self._target()
        with t.lock:
            fv = t.adapter.file_version(p)
            if fv is None:
                raise CadError(DOC_NOT_FOUND, f"{p} is not a {t.adapter.cad} file readable by target {t.id}")
            d = decide_open(fv[0], fv[1], t.adapter.cad, t.adapter.version, write and not native_readback,
                            self.policy.allow_upgrade_save)
            info = t.adapter.read_native(p) if native_readback else t.adapter.open(p, readonly=d.readonly)
        return {"ok": True, "file_version": fv[1], "readonly": d.readonly, "note": d.note, **info}
