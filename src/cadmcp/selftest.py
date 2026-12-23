"""安装自检（cadmcp selftest）：不需要授权、不连接 CAD、不启动服务，只核对程序和随包内容是否完整可用。"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

# 每个内置模板一组能通过校核的输入；rod-pusher 的气缸与 pneumatic-push 这组输入选出的一致
MODULE_INPUTS: dict[str, dict[str, Any]] = {
    "rotary-gripper-arm": dict(actuator_model='ROT-DEMO-20', actuator_source='虚构样本 第2页', body_w_mm=90, body_d_mm=90,
        body_h_mm=55, actuator_mass_kg=1.2, output_flange_d_mm=60, output_pcd_mm=44, output_screw='M5',
        output_holes=4, output_thread_depth_mm=10, pilot_d_mm=20, pilot_h_mm=2, mount_screw='M5',
        mount_pitch_x_mm=70, mount_pitch_y_mm=70, mount_thread_depth_mm=10, output_torque_Nm=4, allow_kinetic_J=0.5,
        allow_load_N=200, allow_moment_Nm=6, max_swing_deg=190, min_swing_time_s=0.3, arm_length_mm=150,
        tool_mass_kg=0.5, tool_cg_height_mm=40, tool_screw='M5', tool_pitch_x_mm=30, tool_pitch_y_mm=30,
        swing_angle_deg=180, swing_time_s=1.0, axis_orientation='vertical', two_end_positions_only=True,
        shock_absorbed=True),
    "rotary-table": dict(indexer_model='IDX-DEMO-110', indexer_source='虚构样本 第1页', body_w_mm=130, body_d_mm=130,
        body_h_mm=80, indexer_mass_kg=6, output_flange_d_mm=90, output_pcd_mm=70, output_screw='M6', output_holes=4,
        output_thread_depth_mm=12, pilot_d_mm=40, pilot_h_mm=3, mount_screw='M6', mount_pitch_x_mm=100,
        mount_pitch_y_mm=100, mount_thread_depth_mm=12, rated_torque_Nm=20, allow_axial_N=800, allow_moment_Nm=40,
        allow_inertia_kgm2=0.3, min_index_time_s=0.4, friction_torque_Nm=0.5, stations=4, load_mass_kg=1.0,
        load_inertia_kgm2=0.001, station_radius_mm=120, station_width_mm=60, station_screw='M5',
        station_hole_pitch_mm=40, disc_diameter_mm=320, disc_thickness_mm=15, process_force_N=50, index_time_s=1.0,
        work_time_s=3, cycle_time_s=5, axis_vertical=True, equal_index=True, impact_on_disc=False),
    "servo-screw-axis": dict(motor_model='SRV-DEMO-200', motor_source='虚构样本 第3页', motor_flange_mm=60,
        motor_length_mm=95, motor_shaft_d_mm=14, motor_shaft_l_mm=30, motor_pcd_mm=70, motor_pilot_d_mm=50,
        motor_flange_t_mm=6, motor_screw='M5', motor_mass_kg=1.1, motor_rated_Nm=0.64, motor_peak_Nm=1.91,
        motor_inertia_kgm2=1.4e-05, motor_rated_rpm=3000, coupling_d_mm=30, coupling_l_mm=35,
        coupling_inertia_kgm2=5e-06, screw_source='虚构样本 第4页', screw_d_mm=16, screw_root_d_mm=13, screw_end_d_mm=12,
        screw_lead_mm=10, screw_dynamic_N=7000, nut_body_d_mm=28, nut_flange_d_mm=48, nut_flange_t_mm=10,
        nut_pcd_mm=38, nut_screw='M5', brg_width_mm=60, brg_height_mm=40, brg_center_height_mm=25,
        fixed_brg_length_mm=25, support_brg_length_mm=20, brg_pitch_mm=46, brg_screw='M6', brg_screw_grip_mm=20,
        rail_screw_grip_mm=9, guide_source='虚构样本 第5页', rail_width_mm=20, rail_height_mm=18, rail_hole_pitch_mm=60,
        rail_screw='M5', rail_assembly_height_mm=50, block_width_mm=44, block_length_mm=65, block_hole_px_mm=36,
        block_hole_py_mm=32, block_screw='M5', block_thread_depth_mm=9, block_mass_kg=0.3, block_dynamic_N=14000,
        block_static_N=23000, rail_spacing_mm=130, block_spacing_mm=100, stroke_mm=300, speed_mm_s=300,
        load_mass_kg=10, cg_x_mm=20, cg_y_mm=15, cg_z_mm=60, process_axial_N=20, process_down_N=50, tool_screw='M6',
        tool_pitch_x_mm=100, tool_pitch_y_mm=80, horizontal_axis=True),
    "xz-transfer": dict(x_model='GCX-DEMO-32', x_source='虚构样本 第4页', x_body_l_mm=200, x_body_w_mm=110,
        x_body_h_mm=60, x_plate_t_mm=16, x_plate_w_mm=110, x_plate_h_mm=60, x_plate_gap_mm=10, x_stroke_mm=150,
        x_guide_rod_mm=20, x_rod_pitch_mm=80, x_extend_force_N=380, x_retract_force_N=320, x_total_mass_kg=4.0,
        x_moving_mass_kg=1.5, x_allow_kinetic_J=1.0, x_max_speed_mm_s=500, x_plate_screw='M6',
        x_plate_pitch_w_mm=80, x_plate_pitch_h_mm=36, x_plate_thread_depth_mm=12, x_mount_screw='M6',
        x_mount_pitch_l_mm=140, x_mount_pitch_w_mm=80, x_mount_thread_depth_mm=12, x_time_s=0.8,
        z_model='GCZ-DEMO-20', z_source='虚构样本 第5页', z_body_l_mm=110, z_body_w_mm=80, z_body_h_mm=36,
        z_plate_t_mm=12, z_plate_w_mm=80, z_plate_h_mm=40, z_plate_gap_mm=8, z_stroke_mm=50, z_guide_rod_mm=10,
        z_rod_pitch_mm=56, z_extend_force_N=150, z_retract_force_N=110, z_total_mass_kg=0.9, z_moving_mass_kg=0.35,
        z_allow_kinetic_J=0.2, z_max_speed_mm_s=500, z_plate_screw='M4', z_plate_pitch_w_mm=60,
        z_plate_pitch_h_mm=22, z_plate_thread_depth_mm=8, z_mount_screw='M5', z_mount_pitch_l_mm=60,
        z_mount_pitch_w_mm=60, z_mount_thread_depth_mm=10, z_time_s=0.4, x_allow_moment_Nm=20, x_guide_play_mm=0.05,
        tool_mass_kg=0.8, tool_cg_drop_mm=60, tool_pitch_x_mm=40, tool_pitch_y_mm=40, grip_time_s=0.3,
        cycle_time_s=5, two_end_positions_only=True, shock_absorbed=True, x_moves_only_when_z_up=True),
    "belt-conveyor": dict(centre_mm=600, belt_model='SAMPLE-PVC2', belt_source='自检用假定值，非样本数据',
        belt_width_mm=150, belt_thickness_mm=2, belt_mass_kg_m2=2.4, belt_min_pulley_mm=50,
        belt_allow_N_mm=8, drum_d_mm=60, product_mass_kg=1, product_len_mm=100, product_width_mm=120,
        pitch_mm=200, takt_s=2, accel_time_s=0.5, belt_friction=0.3, drum_friction=0.3, efficiency=0.7,
        motor_model='SAMPLE-GM60', motor_source='自检用假定值，非样本数据', motor_rpm=34, motor_torque_Nm=5,
        motor_power_W=60, motor_has_speed_control=False, motor_flange_mm=90, motor_len_mm=150,
        motor_screw='M6', motor_pitch_mm=70, motor_bore_mm=20, motor_bore_depth_mm=50, motor_mass_kg=2,
        support_span_mm=500, takeup_percent=1, max_side_deflection_mm=0.5, max_shaft_deflection_mm=0.1,
        conveyor_is_horizontal=True, needs_accumulation=False, needs_chain_drive=False),
    "power-clamp": dict(cylinder_model='SAMPLE-SC40', cylinder_source='自检用假定值，非样本数据', clamp_force_N=300,
        rated_force_N=450, force_at_reach_N=470, rated_arm_mm=60, max_arm_mm=90, reach_mm=50, stroke_clamp_mm=10,
        stroke_swing_mm=12, body_sq_mm=52, body_h_mm=80, rod_d_mm=20, rod_clamp_mm=20, rod_thread='M12x1.25',
        rod_thread_len_mm=30, bottom_screw='M6', bottom_pitch_mm=38, bottom_thread_depth_mm=12,
        cylinder_mass_kg=0.9, work_height_mm=100, height_tol_mm=0.5, load_gap_mm=20,
        press_point_has_rigid_support=True, clamp_force_lifts_part=False, air_loss_hazard=False,
        has_self_lock=False),
    "press-station": dict(press_force_N=8000, actuator_model='SAMPLE-EC80', actuator_source='自检用假定值，非样本数据',
        actuator_force_N=10000, actuator_pull_N=3000, actuator_mass_kg=6, stroke_mm=100, act_body_mm=80,
        act_len_mm=220, rod_d_mm=30, rod_retract_mm=30, rod_thread='M16x1.5', rod_thread_len_mm=24,
        act_screw='M8', act_pitch_mm=60, act_thread_depth_mm=16, rod_play_mm=0.05, work_w_mm=80,
        work_d_mm=60, work_h_mm=50, press_travel_mm=10, load_gap_mm=40, press_offset_mm=10, seat_d_mm=90,
        seat_h_mm=60, head_d_mm=40, max_contact_MPa=150, align_tol_mm=0.1, max_deflection_mm=0.3,
        safety_factor=3, actuator_has_rear_mounting=True, press_is_quasi_static=True, side_load_N=0),
    "screwdriving-station": dict(tool_model='SAMPLE-SD30', tool_source='自检用假定值，非样本数据', torque_Nm=2,
        tool_max_torque_Nm=4, tool_body_d_mm=40, tool_body_len_mm=160, tool_bit_d_mm=10, tool_bit_len_mm=60,
        tool_mass_kg=0.9, screw_len_mm=16, screw_head_h_mm=4, approach_gap_mm=20, down_force_min_N=20,
        down_force_max_N=80, slide_stroke_mm=75, slide_body_w_mm=66, slide_body_d_mm=30,
        slide_body_len_mm=190, carriage_w_mm=66, carriage_t_mm=16, carriage_len_mm=90,
        carriage_pitch_x_mm=40, carriage_pitch_z_mm=60, carriage_screw='M5', carriage_thread_depth_mm=10,
        slide_screw='M5', slide_pitch_x_mm=50, slide_pitch_z_mm=140, slide_thread_depth_mm=10,
        slide_thrust_N=30, slide_lift_N=60, slide_mass_kg=1.4, carriage_mass_kg=0.4,
        allow_pitch_moment_Nm=15, allow_travel_moment_Nm=10, max_tip_shift_mm=0.2, max_twist_deg=0.5,
        screw_is_preloaded=True, screw_axis_vertical=True, needs_auto_feed=False,
        needs_torque_traceability=False, tool_has_torque_monitor=False, tool_body_fit='h9'),
    "base-plate": dict(length_mm=300, width_mm=200, thickness_mm=20, load_is_static=True,
                       holes=[dict(center_x=0, center_y=0, pitch_x=90, pitch_y=30, screw="M8")]),
    "four-post-support": dict(passage_width_mm=80, passage_height_mm=60, plate_length_mm=180, plate_width_mm=120,
                              load_N=500, safety_factor=2, max_deflection_mm=0.1, screw="M8", load_is_static=True,
                              lateral_load_N=0),
    "pneumatic-push": dict(stroke_mm=40, thrust_N=150, pressure_MPa=0.5, load_rate=0.5, install_height_mm=250,
                           side_load_N=0, needs_guide=False, speed_mm_s=100),
    "rod-pusher": dict(cylinder="CYL-ISO32x50", load_is_centered=True, load_is_static=True),
    "two-pin-locator": dict(hole1_mm=10, hole1_upper=0.015, hole1_lower=0, hole2_mm=10, hole2_upper=0.015,
                            hole2_lower=0, x1=-60, y1=0, x2=60, y2=0, pitch_pm_mm=0.1, hole_depth_mm=12,
                            supports=[dict(x=-60, y=40), dict(x=60, y=40), dict(x=0, y=-40)],
                            holes_normal_to_locating_face=True, pins_take_process_load=False),
    "strap-clamp": dict(clamp_force_N=2000, work_height_mm=30, height_tol_mm=0.2, edge_mm=15, retract_mm=12,
                        press_x=0, press_y=0, support_x=0, support_y=0, support_d=16,
                        press_point_has_rigid_support=True, clamp_force_lifts_part=False,
                        needs_power_clamping=False),
    "guided-push": dict(stroke_mm=50, orientation="horizontal", payload_kg=3, cg_ahead_mm=30, cg_offset_mm=20,
                        process_force_N=50, speed_mm_s=200, cushion_energy_J=1.0, pressure_MPa=0.4, load_rate=0.5,
                        load_only_gravity_and_axial=True, torque_about_travel_axis=False, needs_mid_position=False),
    "parallel-gripper": dict(gripper_model="SAMPLE-20", gripper_source="自检用假定值，非样本数据", body_w_mm=50, body_d_mm=26, body_h_mm=45,
    jaw_w_mm=14, jaw_open_x_mm=17, stroke_per_jaw_mm=5, jaw_screw="M4", jaw_hole_pitch_mm=12, mount_screw="M5",
    mount_pitch_x_mm=36, mount_pitch_y_mm=16, mount_thread_depth_mm=8, gripper_mass_kg=0.25, jaw_force_N=50,
    max_finger_length_mm=60, allow_jaw_moment_Nm=3, part_width_mm=60, part_mass_kg=0.2, cg_offset_mm=2,
    grip_height_mm=35, pad_height_mm=10, friction=0.2, accel_m_s2=5, friction_grip_external=True,
    must_hold_on_air_loss=False, internal_grip=False),
}
CORE_TOOLS = 40
_XLSX_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _data() -> str:
    from .gateway.server import _SKILL_CANDIDATES
    from .registry import modules

    package = Path(__file__).resolve().parent
    missing = [name for name in ("data/library.yaml", "data/knowledge", "adapters/solidworks/cadmcp-materials.sldmat")
               if not (package / name).exists()]
    skill = next((p for p in _SKILL_CANDIDATES if p.is_file()), None)
    references = sorted((skill.parent / "references").glob("*.md")) if skill else []
    if missing or not references:
        raise RuntimeError(f"缺少随包文件：{missing or '出图技能'}")
    names = sorted(e.id.partition("/")[2] for e in modules.entries([modules.PACKAGE_ROOT]))
    if names != sorted(MODULE_INPUTS):
        raise RuntimeError(f"内置模板与自检清单不一致：{names}")
    return f"技能参考 {len(references)} 份，模板 {len(names)} 个"


def _templates() -> str:
    from .registry import modules

    for name, inputs in MODULE_INPUTS.items():
        modules.expand(name, inputs, prefix="SELF")
    return f"{len(MODULE_INPUTS)} 个模板展开通过"


def _catalog() -> str:
    from .registry import catalog

    value = catalog.catalog()
    if not value.methods or not value.entries:
        raise RuntimeError("能力库为空")
    return f"能力库 {len(value.entries)} 条，其中方法 {len(value.methods)} 个"


def _step() -> str:
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    from OCP.Message import Message

    from .design.inputs import read_file

    Message.DefaultMessenger_s().ChangePrinters().Clear()  # 写 STEP 的统计信息会混进自检输出
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder).resolve() / "box.step"
        writer = STEPControl_Writer()
        writer.Transfer(BRepPrimAPI_MakeBox(60.0, 40.0, 20.0).Shape(), STEPControl_AsIs)
        if writer.Write(str(path)) != IFSelect_RetDone:
            raise RuntimeError("OCP 写不出 STEP")
        row = read_file(str(path), None, "F1", lambda _: None)
    facts = row["facts"]
    if row["read_status"] != "read" or facts.get("solids") != 1 or facts.get("bbox_mm") != [60, 40, 20]:
        raise RuntimeError(f"STEP 读回不符：{row['read_status']} {row['reason']} {facts}")
    return "OCP 读 STEP：1 个实体，包络 60×40×20 mm"


def write_sample_xlsx(path: Path) -> None:
    def rows(values):
        out = []
        for r, line in enumerate(values, 1):
            cells = "".join(f'<c r="{"AB"[c]}{r}" t="inlineStr"><is><t>{v}</t></is></c>' for c, v in enumerate(line))
            out.append(f'<row r="{r}">{cells}</row>')
        return "".join(out)

    rel = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
           f'<Relationship Id="rId1" Type="{_XLSX_REL}/{{}}" Target="{{}}"/></Relationships>')
    files = {
        "_rels/.rels": rel.format("officeDocument", "xl/workbook.xml"),
        "xl/workbook.xml": f'<workbook xmlns="{_XLSX_MAIN}" xmlns:r="{_XLSX_REL}"><sheets>'
                           '<sheet name="工艺" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rel.format("worksheet", "worksheets/sheet1.xml"),
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{_XLSX_MAIN}"><sheetData>'
                                    + rows([("工序号", "工序名称"), ("10", "压装衬套")]) + "</sheetData></worksheet>",
    }
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)


def _excel() -> str:
    from .design import workbook

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "process.xlsx"
        write_sample_xlsx(path)
        status, reason, _, anchors = workbook.read(path)
    if status == "unread" or not any("压装衬套" in str(v) for v in anchors.values()):
        raise RuntimeError(f"Excel 读取不符：{status} {reason}")
    return "Excel 工艺表解析通过"


def _tools() -> str:
    from .gateway.tool_profile import core_server

    from .gateway import server

    if not server.mcp._tool_manager.get_tool("cad_change_begin").description:
        raise RuntimeError("工具说明为空：编译时去掉了 docstring")
    tools = core_server()._tool_manager.list_tools()
    count = len(tools)
    if empty := [t.name for t in tools if not t.description]:
        raise RuntimeError(f"工具缺少说明：{empty}")
    if count != CORE_TOOLS:
        raise RuntimeError(f"core 工具目录应为 {CORE_TOOLS} 个，实际 {count} 个")
    return f"core 工具 {count} 个"


def _program() -> str:
    """接入配置和开机自启用的程序路径必须真实存在（编译后 sys.executable 指向不存在的 python）。"""
    from .desktop.core import app_executable, is_packaged

    if not is_packaged():
        return "从源码运行"
    path = Path(app_executable())
    if not path.is_file():
        raise RuntimeError(f"找不到主程序 {path}")
    return str(path)


def _runtime() -> str:
    """服务和界面要用到、但平时延迟导入的依赖。"""
    import importlib

    names = ["uvicorn", "cryptography.hazmat.primitives.asymmetric.ed25519", "pypdfium2", "PIL.Image", "xlrd",
             "ortools.sat.python.cp_model", "ortools.graph.python.linear_sum_assignment", "numpy",
             "cadmcp.adapters.solidworks.adapter", "cadmcp.gateway.http_auth", "cadmcp.gateway.rest"]
    if sys.platform == "win32":
        names += ["pythoncom", "pywintypes", "win32com.client", "win32api", "win32con", "win32process", "winreg"]
    for name in names:
        importlib.import_module(name)
    return f"{len(names)} 个运行依赖可导入"


def _com() -> str:
    """pywin32 生成类型库代码（SolidWorks 走同一路径）。用 Windows 自带的脚本运行库验证，不需要 CAD。"""
    from win32com.client import gencache

    module = gencache.EnsureModule("{420B2830-E718-11CF-893D-00A0C9054228}", 0, 1, 0, bForDemand=False)
    if module is None or not hasattr(module, "Dictionary"):
        raise RuntimeError("类型库代码生成失败")
    return f"类型库缓存目录 {gencache.GetGeneratePath()}"


def _processes() -> str:
    """启动 SolidWorks 前要查正在运行的 CAD 程序，查不到就不会启动。"""
    from .win_processes import elevated_by_uac, process_images

    elevated_by_uac()
    images = process_images()
    if os.getpid() not in images:
        raise RuntimeError("进程列表里没有本程序，名单不完整")
    return f"{len(images)} 个进程"


def _step_worker() -> str:
    """几何检查另起子进程做：两个虚构方块隔 10 mm，走工具同一条路径。"""
    import hashlib
    from types import SimpleNamespace

    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    from .gateway.step_review import review

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        writer = STEPControl_Writer()
        writer.Transfer(BRepPrimAPI_MakeBox(10.0, 10.0, 10.0).Shape(), STEPControl_AsIs)
        writer.Write(str(root / "box.step"))
        digest = hashlib.sha256((root / "box.step").read_bytes()).hexdigest()
        scene = dict(moving="b", withdrawal_mm=[10, 0, 0],
                     parts=[dict(id=k, file="box.step", sha256=digest, pose=[[1, 0, 0, x], [0, 1, 0, 0], [0, 0, 1, 0]])
                            for k, x in (("a", 0), ("b", 20))],
                     sites=[dict(tap="a", plate="b", entry_mm=[10, 5, 5], inward=[-1, 0, 0], drill_diameter_mm=2,
                                 drill_depth_mm=4, clearance_diameter_mm=3, web_mm=10, hole_type="plain")])
        manifest = root / "scene.json"
        manifest.write_text(json.dumps(scene), encoding="utf-8")
        result = review(SimpleNamespace(check_read=lambda _: None), str(manifest),
                        hashlib.sha256(manifest.read_bytes()).hexdigest())
    if not result.get("ok") or result["counts"]["instances"] != 2 or result["overlaps"]:
        raise RuntimeError(f"几何检查子进程结果不对：{str(result)[:300]}")
    return "子进程检查 2 个实体，无重叠"


def _pool_pid(_: int) -> int:
    from .gateway import drawing_pool  # noqa: F401  子进程要能导入规划代码

    return os.getpid()


def _planning_processes() -> str:
    """出图规划可选的独立进程（process_planning）。"""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        pid = pool.submit(_pool_pid, 0).result(timeout=120)
    except TimeoutError:
        for child in multiprocessing.active_children():  # 子进程没进入工作状态，不结束它自检会一直等
            child.kill()
        raise RuntimeError("规划进程 120 秒没有响应") from None
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if pid == os.getpid():
        raise RuntimeError("没有另起进程")
    return "可以另起规划进程"


CHECKS: dict[str, Callable[[], str]] = {
    "程序路径": _program, "运行依赖": _runtime, "随包数据": _data, "能力模板": _templates, "能力库": _catalog, "STEP 读取": _step,
    "几何检查子进程": _step_worker, "规划进程": _planning_processes,
    "Excel 解析": _excel, "工具目录": _tools,
}


@contextlib.contextmanager
def _quiet() -> Iterator[None]:
    """OCCT 直接往进程的标准输出打印，挡掉它，让自检结果保持为一份 JSON。"""
    sys.stdout.flush()
    saved, sink = os.dup(1), os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(sink, 1)
        yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)
        os.close(sink)


def run() -> list[dict[str, Any]]:
    checks = dict(CHECKS)
    if sys.platform == "win32":
        checks["SolidWorks 类型库支持"] = _com
        checks["运行中的程序查询"] = _processes
    out = []
    for name, check in checks.items():
        try:
            with _quiet():
                detail, ok = check(), True
        except Exception as exc:  # noqa: BLE001  每项独立报告
            detail, ok = f"{type(exc).__name__}: {exc}", False
        out.append(dict(check=name, ok=ok, detail=detail))
    return out


def main() -> int:
    results = run()
    ok = all(r["ok"] for r in results)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    print(json.dumps(dict(ok=ok, checks=results), ensure_ascii=False, indent=1))
    return 0 if ok else 1
