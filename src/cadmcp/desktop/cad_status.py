"""“状态”页的机械设计软件连接情况。只读服务里已有的登记和系统进程表：不调用 CAD、不启动软件，可在界面线程上算。"""
from __future__ import annotations

import csv
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

NAMES = {"solidworks": "SolidWorks", "creo": "Creo", "inventor": "Inventor", "nx": "Siemens NX", "solidedge": "Solid Edge",
         "catia": "CATIA", "freecad": "FreeCAD", "solvespace": "SolveSpace"}
PROCESSES = {"solidworks": {"sldworks.exe"}, "creo": {"xtop.exe", "parametric.exe"}, "inventor": {"inventor.exe"},
             "nx": {"ugraf.exe"}, "solidedge": {"edge.exe"}, "catia": {"cnext.exe"}}


@dataclass(frozen=True)
class CadRow:
    name: str
    state: str  # connected | closed | waiting | failed | simulated | off
    label: str
    detail: str = ""


def running_processes() -> set[str] | None:
    """正在运行的程序文件名（小写）。查不到或不是 Windows 返回 None（不据此判断软件是否关闭）。"""
    if sys.platform != "win32":
        return None
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], check=True, capture_output=True, text=True, errors="replace",
                             creationflags=0x08000000, timeout=15).stdout  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return None
    return {row[0].casefold() for row in csv.reader(out.splitlines()) if row}


def _title(worker: dict[str, Any]) -> str:
    cad = worker.get("cad") or worker.get("adapter", "")
    return f"{NAMES.get(cad, cad)} {worker.get('version', '')}".strip()


def _row(service: Any, tid: str, worker: dict[str, Any], processes: set[str] | None) -> CadRow:
    title, adapter = _title(worker), worker.get("adapter", "mock")
    if adapter == "mock":
        return CadRow(title, "simulated", "模拟", "没有连接真实软件，只出预览")
    images = PROCESSES.get(adapter)
    opened = None if processes is None or images is None else bool(images & processes)
    error = service.target_errors.get(tid, "")
    if tid in service.targets:
        if opened is False:
            return CadRow(title, "closed", "软件已关闭", "之前连接过。AI 再使用时如果报错，请先停止再启动服务")
        return CadRow(title, "connected", "已连接")
    if error:
        return CadRow(title, "failed", "连接失败", error)
    if tid in service._on_demand:
        return CadRow(title, "waiting", "未连接", "软件已打开，AI 首次使用时连接" if opened else "AI 首次使用时自动打开并连接")
    return CadRow(title, "waiting", "正在连接")  # 连接刚完成、还没登记的一瞬间


def cad_rows(service: Any, installed: list[str], processes: set[str] | None) -> list[CadRow]:
    """service 为 None = 服务没有运行。installed 为本机装有的 SolidWorks 年份。"""
    workers = dict(service.workers) if service is not None else {}
    rows = [_row(service, tid, worker, processes) for tid, worker in workers.items()]
    used = {str(w.get("version")) for w in workers.values() if w.get("adapter") == "solidworks"}
    for year in installed:
        if service is None:
            rows.append(CadRow(f"SolidWorks {year}", "off", "未连接", "本机已安装；服务没有启动"))
        elif year not in used:
            rows.append(CadRow(f"SolidWorks {year}", "off", "未启用", "本机已安装，但“设置”页的 CAD 节点配置里没有启用"))
    return rows


def summary(rows: list[CadRow]) -> str:
    names = [r.name for r in rows if r.state == "connected"]
    return "已连接 " + "、".join(names) if names else "未连接设计软件"
