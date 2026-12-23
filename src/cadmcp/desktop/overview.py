"""首页背后的逻辑，不依赖 Qt：总状态和下一步、AI 调用的中文说法、最近的图纸文件夹。"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .. import output_areas
from .cad_status import CadRow
from .workload import _policy

THUMBNAIL = ".thumbnail.png"

TOOL_NAMES = {
    "cad_get_workflow": "读取设计要求", "cad_plan_workflow": "安排步骤", "cad_get_conventions": "读取出图约定",
    "cad_get_interface": "读取接口说明", "cad_get_capabilities": "查看可用能力", "cad_list_targets": "查看设计软件",
    "cad_select_target": "选择设计软件", "cad_reconnect_sw": "重新连接 SolidWorks", "cad_change_begin": "开始画图",
    "cad_change_status": "查看进度", "cad_checkpoint": "存档当前进度", "cad_change_rollback": "退回到存档",
    "cad_change_commit": "发布图纸", "cad_build_part": "建零件", "cad_build_assembly": "装配",
    "cad_build_drawing": "出工程图", "cad_build_checked": "建模并检查", "cad_build_frame": "建机架",
    "cad_build_missing_drawings": "补出缺的图纸", "cad_build_missing_part_drawings": "补出缺的零件图",
    "cad_build_round_sleeve": "建圆套", "cad_draw_parallel": "批量出图", "cad_restore_part": "恢复零件",
    "cad_restore_part_drawing": "恢复零件图", "cad_set_parameters": "改尺寸参数", "cad_set_project_parameters": "改项目参数",
    "cad_move_plate_holes": "移动板上的孔", "cad_get_model": "读取模型", "cad_get_structure": "读取装配结构",
    "cad_validate": "检查设计", "cad_verify_drawing": "核对图纸", "cad_prepare_review": "准备签审图纸",
    "cad_check_interference": "检查干涉", "cad_export": "导出文件", "cad_export_bom": "导出明细表",
    "cad_export_release": "导出发布包", "cad_pack_release": "打包发布", "cad_receive_delivery": "接收旧版图纸",
    "cad_calc": "工程计算", "cad_find_similar": "查找相似件", "cad_search_library": "查找标准件",
    "cad_open_existing": "打开已有文件", "cad_inspect_existing": "查看已有文件", "cad_edit_existing": "修改已有文件",
    "cad_change_writeback": "写回修改", "cad_job_status": "查看后台任务", "cad_job_cancel": "取消后台任务",
    "cad_doc_read": "读取文档", "cad_doc_set": "修改文档属性", "cad_doc_export": "导出文档",
    "cad_project_begin": "新建设计项目", "cad_project_put": "保存设计内容", "cad_project_get": "读取设计内容",
    "cad_project_check": "检查设计方案",
}


def tool_name(tool: str) -> str:
    return TOOL_NAMES.get(tool, tool)


def duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} 秒"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} 分 {rest} 秒" if minutes < 60 else f"{minutes // 60} 小时 {minutes % 60} 分"


# ---------- 总状态 ----------
@dataclass(frozen=True)
class Situation:
    service: str = "stopped"          # running | starting | stopping | stopped
    error: str = ""                   # 上次启动失败的原因
    licensed: bool = True
    license_reason: str = ""
    cad: tuple[CadRow, ...] = ()
    unsupported_sw: bool = False      # 本机装的 SolidWorks 版本不在支持范围
    busy: bool = False                # AI 有调用正在执行
    called: bool = False              # 本次启动后收到过 AI 的调用
    http: bool = True                 # 客户端连本程序的服务（否则各自启动）


@dataclass(frozen=True)
class Status:
    tone: str                                   # ok | warn | bad | off | busy
    title: str
    detail: str
    actions: tuple[tuple[str, str], ...] = ()   # (动作, 按钮文字)，第一个是主按钮


def status(s: Situation) -> Status:
    if not s.licensed:
        return Status("bad", "还没有激活授权", f"{s.license_reason}。激活后服务才能启动。", (("license", "去激活"),))
    if s.service == "stopping":
        return Status("busy", "正在停止服务…", "要等正在执行的 CAD 操作做完，请稍候。")
    if s.service == "starting":
        return Status("busy", "服务正在启动…", "连接设计软件可能需要一两分钟，不用做别的。")
    if s.service != "running":
        if s.error:
            return Status("bad", "服务启动失败", s.error,
                          (("start", "再启动一次"), ("logs", "查看日志"), ("settings", "打开设置")))
        return Status("off", "服务没有启动", "点“启动服务”，AI 才能画图。", (("start", "启动服务"),))
    by_state: dict[str, list[CadRow]] = {}
    for r in s.cad:
        by_state.setdefault(r.state, []).append(r)
    if failed := by_state.get("failed"):
        return Status("bad", f"{failed[0].name} 连接失败",
                      f"{failed[0].detail}\n先确认软件已经打开、没有停在某个对话框上，再点“重启服务”。",
                      (("restart", "重启服务"), ("logs", "查看日志")))
    if s.busy:
        return Status("busy", "AI 正在画图", "进度见下面“AI 正在做什么”。这时不要手动操作 SolidWorks。")
    first = () if s.called or not s.http else (("clients", "第一次使用？看接入方法"),)
    if by_state.get("connected"):
        return Status("ok", "一切就绪，AI 可以画图了", "在 ChatGPT 里直接说要画什么就行。", first)
    if closed := by_state.get("closed"):
        return Status("warn", f"{closed[0].name} 没有打开", "请打开它；如果 AI 之后报错，点“重启服务”。",
                      (("restart", "重启服务"),))
    if waiting := by_state.get("waiting"):
        return Status("ok", "一切就绪，AI 可以画图了",
                      f"{waiting[0].name} 还没连接：AI 第一次画图时会自动打开并连接，你也可以先自己打开。", first)
    if s.unsupported_sw:
        return Status("warn", "本机的 SolidWorks 版本不支持", "支持 2020–2026。现在只能出预览图，不会生成 SolidWorks 文件。")
    return Status("warn", "没有接上 SolidWorks", "现在只能出预览图，不会生成 SolidWorks 文件。请在“设置”的高级部分检查节点配置。",
                  (("settings", "打开设置"), *first))


# ---------- 图纸保存位置 ----------
@dataclass(frozen=True)
class Folder:
    name: str
    path: Path
    changed: float
    thumbnails: tuple[tuple[Path, float], ...] = ()   # (缩略图, 改动时间)，最合适的在前


def thumbnail_candidates(project: Path) -> tuple[tuple[Path, float], ...]:
    """<项目>/模型图纸/<模型名>.thumbnail.png：装配优先于零件，同类里新的在前。只读。"""
    found = []
    for image in (project / output_areas.MODEL_DIR).glob("*" + THUMBNAIL):
        try:
            changed = image.stat().st_mtime
        except OSError:
            continue
        try:
            spec = json.loads((image.parent / f"{image.name[:-len(THUMBNAIL)]}.spec.json").read_text(encoding="utf-8"))
            assembly = spec.get("kind") == "assembly"
        except (OSError, ValueError, AttributeError):  # 规格正在写或读不了：按零件算
            assembly = False
        found.append((assembly, changed, image))
    return tuple((image, changed) for _, changed, image in sorted(found, reverse=True))


def recent_folders(node_config: str = "", workspace: str = "", limit: int = 5) -> list[Folder]:
    """本平台登记过的项目文件夹，最近改动的在前。只读登记文件。"""
    root = _policy(node_config, workspace).workspace_root
    found: dict[Path, float] = {}
    for area in output_areas.existing(root, "sessions"):  # <output_dir>/<项目>/模型图纸、导出
        changed = area.stat().st_mtime
        found[area.parent] = max(changed, found.get(area.parent, 0))
    pictures = {path: thumbnail_candidates(path) for path in found}
    for path, images in pictures.items():  # 覆盖已有文件不一定改变文件夹的时间
        found[path] = max([found[path], *(changed for _, changed in images)])
    ordered = sorted(found.items(), key=lambda item: item[1], reverse=True)
    return [Folder(path.name, path, changed, pictures[path]) for path, changed in ordered[:limit]]


# ---------- 拆解和进度 ----------
@dataclass(frozen=True)
class Plan:
    project: str
    request: str
    needs: tuple[str, ...]
    items: tuple[tuple[str, ...], ...]   # 名称、作用、关键尺寸、材料、数量、状态
    steps: tuple[tuple[str, bool], ...]  # (内容, 做完没有)
    assumptions: tuple[str, ...]
    priorities: tuple[str, ...]
    file: Path | None


def latest_plan(node_config: str = "", workspace: str = "") -> Plan | None:
    """最近一次开始画的拆解表和完成情况。只读；完成与否看模型目录里有没有这个模型。"""
    from ..gateway import breakdown

    root = _policy(node_config, workspace).workspace_root
    found = sorted(root.glob(f"c-*/{breakdown.FILE}"), key=lambda p: p.stat().st_mtime, reverse=True) if root.is_dir() else []
    for path in found[:3]:
        if (plan := breakdown.load(path.parent)) is None:
            continue
        work = output_areas.work_and_out(path.parent)[0]
        if not work.is_dir():
            continue
        built = {p.name[:-len(".spec.json")] for p in work.glob("*.spec.json")}
        items = tuple((i.name, i.role, i.size, i.material, str(i.qty),
                       "外购" if i.kind == "purchased" else "已建好" if i.model in built else "未建") for i in plan.items)
        steps = tuple((f"第 {r['step']} 步：{r['do']}", r["done"]) for r in breakdown.progress(plan, built)["steps"])
        output = work.parent != path.parent
        table = (work.parent if output else path.parent / "out") / breakdown.TABLE
        return Plan(work.parent.name if output else path.parent.name, plan.request,
                    tuple(f"{n.need} → {n.how}" for n in plan.needs), items, steps, tuple(plan.assumptions),
                    tuple(f"{title}：{getattr(plan.priorities, key)}" for key, title in breakdown.PRIORITY.items()),
                    table if table.is_file() else None)
    return None


def pending_count(rows: Sequence[dict]) -> int:
    """要工程师签的审批门个数。"""
    return sum(1 for row in rows for gate in row["gates"].values()
               if gate["status"] != "valid" and gate["signable"] and not gate.get("optional"))
