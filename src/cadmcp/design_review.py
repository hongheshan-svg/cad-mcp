"""Summarize design decisions separately from CAD and print verification."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import PureWindowsPath

from .bom_sheet_review import bom_sheet_review


_THICKNESS_RANGE = re.compile(r"(?:板厚|厚度)\s*[：:]?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*[-–—~～至]\s*"
                              r"(\d+(?:\.\d+)?)\s*mm\b", re.IGNORECASE)


def interference_summary(row: dict) -> str:
    if row["status"] == "matched":
        return f"{row['matched_count']} 处重叠读数一致"
    if row["status"] == "changed":
        before = sum(item["count"] for item in row["before_only"])
        after = sum(item["count"] for item in row["after_only"])
        return f"{row['matched_count']} 处读数一致，仅改前 {before} 处，仅改后 {after} 处，复核位置及体积"
    return {"configuration_changed": "明细表构型不同，分开复核",
            "configuration_unverified": "缺少唯一的原生明细表构型，待复核",
            "outside_scope": "仅一版包含此装配，核对审图范围",
            "unavailable": "缺少完整的精确干涉定位证据，待复核"}[row["status"]]


def design_review(report: dict) -> list[dict]:
    """Return evidence and open engineering decisions in project priority order."""
    safety, cost, manufacture, installation = [], [], [], []
    stated = report.get("stated_priorities", {})
    for rows, key in ((safety, "safety"), (cost, "cost"), (manufacture, "manufacture"), (installation, "installation")):
        if text := stated.get(key):
            rows.append(f"AI 拆解时写的依据，待核对 · {text}")
    for r in report.get("part_strength", {}).get("results", ()):
        safety.append(f"强度 {r['model']}：" + ("没通过，" + "；".join(r["problems"]) if r["problems"] else
                      "公式不适用，待工程师核算" if r["status"] == "engineer" else
                      "按不受力处理，待核对" if r["status"] == "unloaded" else "手算公式通过，核对载荷和许用值") + f" · {r['load']}")
    if missing := report.get("part_strength", {}).get("missing"):
        safety.append(f"还没核算强度：{'、'.join(missing)}")
    if source := report.get("source_review"):
        safety.append(f"有 {len(source['parts'])} 种待复核零件，禁止投产。各级装配用量分别统计。")
    for assembly in report.get("assemblies", ()):
        name = PureWindowsPath(assembly["name"]).name
        check = assembly["interference"]
        count = check.get("count")
        if check["status"] == "verified" and check.get("method") == "exact" and type(count) is int:
            safety.append(f"{name} 当前姿态检出 {count} 处静态干涉" + ("，逐处核实配合与碰撞" if count else ""))
        else:
            safety.append(f"{name} 缺少完整的精确干涉结果")
        if mounting := assembly.get("mounting"):
            if mounting["status"] == "verified":
                installation.append(f"{name} 安装位 {mounting['matched']}/{mounting['total']} 匹配，"
                                    "已核对底孔、通孔及规格中指定的沉孔圆柱段，螺纹啮合与工具空间另审")
            else:
                installation.append(f"{name} 安装孔壁核验未通过，暂停出图及发布")
        if insert := assembly.get("insert"):
            if insert["status"] == "verified":
                installation.append(f"{name} 嵌件贴底 {insert['matched']}/{insert['total']} 匹配，"
                                    "另核尺寸极限、压紧变形和功能试验")
            else:
                safety.append(f"{name} 嵌件贴底未通过，暂停出图及发布")
        for bom in assembly.get("boms", ()):
            scope = "原生明细" if bom.get("source") == "cad" else "规格明细" if bom.get("source") == "specification" else "明细"
            lines = f" {bom['lines']} 行" if "lines" in bom else ""
            state = "已回读" if bom["status"] == "verified" else "待核对"
            cost.append(f"{name} {scope}{lines}，{state}")
            cost.extend(f"{issue['target']} · {issue['message']}" for issue in bom.get("findings", ())
                        if issue.get("severity") in ("warning", "error"))

    for row in report.get("comparison", {}).get("assembly_interferences", ()):
        safety.append(f"{PureWindowsPath(row['name']).name} · 干涉对照 · {interference_summary(row)}")
    for name, row in report.get("mounting_coverage", {}).items():
        base = row["baseline"]
        summary = (f"{name} 独立安装位 {row.get('matched', 0)}/{len(base['required'])}，"
                   f"依据 {base['source']} 版次 {base['revision']}")
        if row["passed"]:
            installation.append(summary)
        else:
            safety.append(summary + "，检查未通过，暂停发布")
    if pending := report.get("pending_calculations"):
        safety.append("选型计算或本版参数待核对 · " + "、".join(pending))
    if missing := report.get("missing_part_drawings"):
        manufacture.append("缺零件图 · " + "、".join(row["name"] for row in missing))
    if missing := report.get("missing_assembly_drawings"):
        installation.append("缺装配图 · " + "、".join(row["name"] for row in missing))
    for model in report.get("models", ()):
        drills = model.get("side_drill_clearances", ())
        for kind, description in (("profile", "侧钻底孔至截面轮廓"), ("pair", "共面轴线的异面底孔之间")):
            if rows := [row for row in drills if row["kind"] == kind]:
                nearest = min(rows, key=lambda row: row["wall_mm"])
                result = (f"最小名义净距 {nearest['wall_mm']:.3f} mm" if nearest["status"] == "separate"
                          else "进刀面缺失或净距为零")
                manufacture.append(f"{model['name']} · {description}核对 {len(rows)} 处，{result}"
                                   f"（{nearest['target']}），按规格钻形计算，另核实螺纹及加工偏差")
        if pairs := model.get("opposed_drill_pairs"):
            nearest = min(pairs, key=lambda row: row["cut_gap_mm"])
            manufacture.append(f"{model['name']} · 对钻盲孔 {len(pairs)} 对，含钻尖最小名义净距 "
                               f"{nearest['cut_gap_mm']:.3f} mm（{nearest['target']}），"
                               f"局部进刀面间距 {nearest['entry_span_mm']:.3f} mm，另核实公差和其他切除")
        if walls := model.get("profile_clearances"):
            closest = min(walls, key=lambda row: row["wall_mm"])
            gap = closest["wall_mm"]
            result = f"最小名义净距 {gap:.3f} mm" if gap > 1e-6 else "孔边与轮廓相切或破边"
            manufacture.append(f"{model['name']} · 按规格核对 {len(walls)} 处孔槽至板件轮廓，"
                               f"{result}（{closest['target']}），另核实加工偏差和紧固件空间")
        for issue in model.get("findings", ()):
            if issue.get("severity") not in ("warning", "error"):
                continue
            if issue["rule"] == "M002":
                safety.append(f"{model['name']} · M002 · {issue['message']}，确认前勿据此选型")
                data = model.get("mass_balance", {})
                if data.get("status") == "review":
                    cost.append(f"{model['name']} · CAD 回读 {data['cad_mass_kg']*1000:.3f} g，"
                                f"同体积按规格估算 {data['same_volume_spec_mass_kg']*1000:.3f} g，"
                                f"体积差影响 {data['volume_effect_kg']*1000:+.3f} g，"
                                f"密度差影响 {data['density_effect_kg']*1000:+.3f} g，报价前核实")
                else:
                    cost.append(f"{model['name']} · 无法核实质量与体积，估料前复查")
                continue
            if issue["rule"] == "R018":
                safety.append(f"{model['name']} · R018 · {issue['message']}，确认前勿据此选型")
                if data := model.get("density_review"):
                    cost.append(f"{model['name']} · CAD 回读 {data['cad_mass_kg']*1000:.3f} g，"
                                f"同体积按项目库估算 {data['library_mass_kg']*1000:.3f} g，报价前核实材料")
                else:
                    cost.append(f"{model['name']} · 密度差异待核，缺少匹配的 CAD 质量与密度回读")
                continue
            target = installation if model["kind"] == "assembly" else manufacture
            target.append(f"{model['name']} · {issue['rule']} · {issue['message']}")

    drawings = report.get("drawings", ())
    manufacture.extend(bom_sheet_review(report))
    if drawings:
        verified = sum(row["native"]["status"] == row["pdf"]["status"] == "verified" for row in drawings)
        manufacture.insert(0, f"{len(drawings)} 张图中 {verified} 张完成原生与 PDF 回读，"
                             f"{len(report.get('pending_native_drawings', ()))} 张存在待核的图面或关联问题")
        for row in drawings:
            native = row["native"]
            for note in row["pdf"].get("technical_note_print_checks", ()):
                if note.get("status") != "verified":
                    continue
                for low, high in _THICKNESS_RANGE.findall(note.get("text") or ""):
                    manufacture.append(f"{row['name']} 第 {note['page']} 页厚度范围 {low}–{high} mm，"
                                       "核对毛坯、成品标注与验收口径")
            if native.get("dangling"):
                installation.append(f"{row['name']} 有 {native['dangling']} 项悬空标注")
            for page in row["pdf"].get("balloon_frame_print_checks", ()):
                for clash in page.get("leader_conflicts", ()):
                    items = "、".join(mark["item"] for mark in clash["members"])
                    installation.append(f"{row['name']} 第 {page['page']} 页序号 {items} 引线待复核")
        materials = Counter(cell["text"] for row in drawings if row["native"]["status"] == "verified"
                            for cell in row["native"].get("title_metadata_cells", ())
                            if cell.get("property") == "Material" and cell.get("text"))
        if materials:
            cost.append("标题栏材料记录 · " + "、".join(f"{mat} {qty} 处" for mat, qty in sorted(materials.items())))

    return [
        {"criterion": "safety", "title": "安全第一", "evidence": safety,
         "action": "核实载荷、全行程及异常工况，检查防护、锐边、失稳和检修风险。风险未关闭时只供审图。"},
        {"criterion": "cost", "title": "成本第二", "evidence": cost,
         "action": "仅比较满足安全和功能要求的可行方案。核对用量、余量、标准件复用、加工、装配与维护成本。"},
        {"criterion": "manufacturability", "title": "易于制造", "evidence": manufacture,
         "action": "确认材料与厚度、装夹和检测基准、刀具可达性、孔边余量、功能公差与表面处理。"},
        {"criterion": "installation", "title": "易于安装", "evidence": installation,
         "action": "对照配作件复核定位面、孔距、方向、防错、安装顺序、紧固及拆换空间。"},
    ]
