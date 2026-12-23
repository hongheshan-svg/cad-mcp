"""技术要求与标题栏内容、孔标注与公差文字。"""
from __future__ import annotations

import math
import re
from datetime import date
from decimal import Decimal
from unicodedata import normalize

from .. import general_tolerances
from ..errors import CadError, SPEC_INVALID
from ..expr import evaluate
from ..ir.counterbore_channels import counterbore_channels
from ..ir.drawing import DrawingSpec
from ..ir.resolve import ResolvedPart
from .base import drawing_mass_label, scale_label, vc, VIEW_AXES, vrange
from .geometry import text_width
from .shaft_common import _shaft_dia_label


def parameter_notes(notes: list[str], parameters: dict[str, float]) -> list[str]:
    """Expand explicit numeric expressions against this drawing's resolved model."""
    def number(match):
        expression = match.group(1).strip()
        if not expression:
            raise CadError(SPEC_INVALID, "empty drawing note expression")
        try:
            value = evaluate(expression, parameters)
        except (ArithmeticError, ValueError, TypeError, RecursionError) as exc:
            raise CadError(SPEC_INVALID, f"invalid drawing note expression {expression!r}") from exc
        if not math.isfinite(value):
            raise CadError(SPEC_INVALID, f"non-finite drawing note expression {expression!r}")
        # Never use scientific notation or silently round to a drawing tolerance.
        text = format(Decimal(str(value)), "f") if value else "0"
        return text.rstrip("0").rstrip(".") if "." in text else text

    rendered = []
    for note in notes:
        line = re.sub(r"\[\[=([^\[\]]*)\]\]", number, note)
        if "[[=" in line:
            raise CadError(SPEC_INVALID, f"malformed drawing note expression in {note!r}")
        rendered.append(line)
    return rendered


def wrap_note(line: str, width_mm: float = 170.0) -> list[str]:
    """过长的行折开，续行缩进；有空格时在空格处断，不拆开数字。"""
    out = []
    while line:
        cut = len(line)
        while cut > 1 and text_width(line[:cut], 3.5) > width_mm:
            cut -= 1
        if cut < len(line) and (space := line.rfind(" ", len(line) - len(line.lstrip()) + 1, cut + 1)) > cut * 2 // 3:
            cut = space
        out.append(line[:cut])
        line = "   " + line[cut:].lstrip() if line[cut:].strip() else ""
    return out


def _dedupe_notes(extra: list[str], auto: list[str]) -> list[str]:
    """Deduplicate complete requirements while preserving additional shop instructions."""
    def body(note: str) -> str:
        return re.sub(r"^\d+(?:、\s*|\.\s+)", "", note.strip()).rstrip("。.").strip()

    def key(note: str) -> str:
        return " ".join(normalize("NFKC", body(note)).split())

    seen = {key(note) for note in auto}
    if key("锐边倒钝，去毛刺") in seen:
        seen.update(key(note) for note in ("锐边去毛刺", "去毛刺", "锐边倒钝"))
    out = []
    for note in extra:
        normalized = key(note)
        if normalized and normalized not in seen:
            out.append(body(note))
            seen.add(normalized)
    return out


def _channel_print_targets(plan, spec, part):
    """Project through-slot edges and paired circular rims relative to the view center."""
    from ..section import open_channel

    if not any(h.cbore for h in part.holes) or not part.pockets:
        return
    box = part.bbox
    pockets = {p["name"]: p for p in part.pockets}
    pairs = _paired_mouths(spec, part, list(counterbore_channels(part)))
    for hole, row in ((hole, row) for hole, cuts, _ in pairs for row in cuts):
        face = hole.face
        view = next((v for v in plan.views if v.type == face), None)
        if not view:
            continue
        pk = pockets[row["pocket"]]
        along = 0 if pk["face"] in ("left", "right") else 1
        across = 1 - along
        low, high = vrange(box, "xy"[across])
        slot = open_channel(pk, along, low, high, box.zmin, box.zmax)
        if not slot:
            continue
        inst = next(i for i in hole.instances if i.index == row["instance"])
        axes = VIEW_AXES[face]
        offset = [(vc(inst.xyz, axis) - sum(vrange(box, axis))/2)*view.scale for axis in axes]
        sign = -1 if axes[across].startswith("-") else 1
        edge = min(slot[:2], key=lambda x: abs(x-inst.xyz[across]))
        view.channel_rims.append(dict(group=hole.name, instance=inst.index, offset_mm=offset,
                                      along=along, edge_offset_mm=sign*(edge-inst.xyz[across])*view.scale,
                                      radii_mm=[hole.drill*view.scale/2, row["diameter_mm"]*view.scale/2]))


def _paired_mouth_notes(spec, part, channels):
    for _, _, note in _paired_mouths(spec, part, channels):
        yield note


def _paired_mouths(spec, part, channels):
    """Reference wall heights only when two visible mouths are unambiguous."""
    views = {v.type for v in spec.views}
    for hole in part.holes:
        face = hole.face
        if (not hole.cbore or face not in ("top", "bottom") or face not in views
                or hole.at is not None or len(hole.instances) != 2):
            continue
        diameter, _ = hole.cbore
        if any(h is not hole and h.face == face and h.cbore and abs(h.cbore[0]-diameter) < 1e-6
               for h in part.holes):
            continue
        cuts = [c for c in channels if c["group"] == hole.name]
        if (len(cuts) != 2 or len({c["instance"] for c in cuts}) != 2
                or any(c["reaches_seat"] or not c["opens_rim"] for c in cuts)):
            continue
        heights = {c["instance"]: "、".join(f"{h:g}" for h in c["wall_levels_mm"]) for c in cuts}
        if len(set(heights.values())) == 1:
            continue
        view = "俯视图" if face == "top" else "仰视图"
        for axis, ends in zip(VIEW_AXES[face], ("左右", "下上")):
            a, b = sorted(hole.instances, key=lambda i: vc(i.xyz, axis))
            if vc(b.xyz, axis) - vc(a.xyz, axis) > diameter:
                yield hole, cuts, (f"{view} Φ{diameter:g} 沉孔壁高（参考）"
                                   f"{ends[0]}孔 {heights[a.index]}，{ends[1]}孔 {heights[b.index]}")
                break


def _notes_and_title(spec: DrawingSpec, p: ResolvedPart, sheet: str, scale: float, today: date | None,
                     *, tray_pitch_dimension: bool = False):
    notes = ["技术要求："]
    n = 1
    if not p.casting.get("blank"):  # 铸件毛坯：尺寸公差按 GB/T 6414（见铸造要求），不倒钝去毛刺
        include_geometry = not p.base_type.startswith("weldment") and p.base_type != "sheet_metal"
        notes.extend(f"{i}. {note}" for i, note in enumerate(
            general_tolerances.drawing_notes(spec, include_geometry=include_geometry), 1))
        n = len(notes)
        notes.append(f"{n}. 锐边倒钝，去毛刺。")
        n += 1
    if p.surface_treatment and p.surface_treatment != "无":
        notes.append(f"{n}. 表面处理：{p.surface_treatment}。")
        n += 1
    if p.heat.get("text"):
        notes.append(f"{n}. {p.heat['text']}。")
        n += 1
    if p.heat.get("local"):  # 合并同一工艺的轴颈；直径名写出来，原生图上没有粗点画线时也看得懂
        groups: dict[str, list[str]] = {}
        for lh in p.heat["local"]:
            groups.setdefault(lh["text"], []).append(_shaft_dia_label(p, lh["step"], False))
        for text, names in groups.items():
            uniq = [f"{x}（{names.count(x)} 处）" if names.count(x) > 1 else x for x in dict.fromkeys(names)]
            notes.append(f"{n}. {'、'.join(uniq)} 轴颈表面（图中粗点画线处）{text}。")
            n += 1
    asm = [h for h in getattr(p, "cross_holes", []) if h.get("at_assembly")]
    if asm:
        what = "、".join(h["callout"].replace(" 配作", "") for h in asm)
        notes.append(f"{n}. {what} 孔与相配件装配后配钻{'铰' if any(h['tol'] for h in asm) else ''}。")
        n += 1
    if p.shoulder_fillets:
        notes.append(f"{n}. 未注轴肩圆角 R{p.shoulder_fillets[0]['R']:g}。")
        n += 1
    if p.base_type == "shaft" and p.shaft_chamfer and not any("bore_profile" in f for f in p.shaft_features):
        notes.append(f"{n}. 未注倒角 C0.5。")
        n += 1
    for side in ("start", "end"):
        if taper := p.shaft_end_tapers.get(side):
            length, diameter = taper
            end = "轴段起始端" if side == "start" else "轴段终止端"
            notes.append(f"{n}. {end}锥面理论端径 Φ{diameter:g}，至圆柱理论交线的轴向长度 {length:g} mm。")
            n += 1
    keep = {h["keep"] for h in p.center_holes}
    if keep & {"required", "forbidden"}:
        where = "两端" if len(p.center_holes) == 2 else ""
        notes.append(f"{n}. {where}中心孔完工后{'须保留' if 'required' in keep else '不得保留'}（GB/T 4459.5）。")
        n += 1
    if p.base_type.startswith("weldment"):
        ks = sorted({w["size"] for w in p.welds})
        k0 = max(ks, key=lambda k: sum(1 for w in p.welds if w["size"] == k)) if ks else 3
        proc = p.weld_options.get("process", "135")
        how = {"135": "CO2 气体保护焊（135），焊丝 ER50-6", "111": "焊条电弧焊（111），焊条 E4303",
               "141": "钨极氩弧焊（141）"}[proc]
        notes.append(f"{n}. {how}，坡口按 GB/T 985.1；未注焊缝 K{k0:g} 连续角焊缝。")
        notes.append(f"{n + 1}. 焊缝饱满，无夹渣、气孔、咬边、未焊透。")
        notes.append(f"{n + 2}. 焊后清渣去飞溅，校正变形；"
                     + ("整体去应力退火后再加工。" if p.weld_options.get("stress_relief") else "型材切口去毛刺。"))
        n += 3
        machined = [b["name"] for b in p.weld_bodies if b.get("machined")]
        if machined:
            notes.append(f"{n}. {'、'.join(machined)} 上表面焊后加工，平面度 0.1，孔位以加工面为基准。")
            n += 1
        if p.weld_options.get("end_caps") and p.weld_options.get("open_ends"):
            notes.append(f"{n}. 敞口管端（{len(p.weld_options['open_ends'])} 处）装塑料堵头。")
            n += 1
    for line in p.casting.get("notes", []):
        notes.append(f"{n}. {line}")
        n += 1
    if not p.casting:  # 铸造材料但没做毛坯设计（如车削的灰铸铁端盖）：仍要写铸件质量与去应力要求
        from ..materials import cast_part_notes
        for line in cast_part_notes(p.material):
            notes.append(f"{n}. {line}")
            n += 1
    if p.base_type == "sheet_metal" and p.bends:
        bd = p.bends[0]
        if p.tray:
            notes.append(f"{n}. 板厚 {p.thickness:g} mm，未注内 R{bd['radius']:g}。")
            notes.append(f"{n+1}. 展开系数 K={bd['k_factor']:g}，下料前核对折弯工艺。")
            n += 1
        else:
            notes.append(f"{n}. 板厚 t{p.thickness:g}；未注折弯内半径 R{bd['radius']:g}；"
                         f"展开按 K={bd['k_factor']:g} 计算，下料前按本厂折弯工艺核对。")
        n += 1
        if p.tray:
            end, side, _ = p.bends
            notes.extend([f"{n}. 端法兰内长 {end['length']:g} mm，折弯 {end['angle']:g}°。",
                          f"{n+1}. 侧法兰各长 {side['length']:g} mm，各折弯 {side['angle']:g}°。"])
            n += 2
            if p.tray.hole_centers:
                positions = p.tray.hole_positions
                note = f"{n}. 端法兰 {len(positions)}×Φ{p.tray.hole_diameter:g} 通孔"
                if len(positions) == 2 and abs(positions[0][1] - positions[1][1]) < 1e-6:
                    y0, y1 = sorted(y for y, _ in positions)
                    notes.append(f"{note}。" if tray_pitch_dimension else f"{note}，孔距 {y1-y0:g} mm。")
                    notes.append(f"{n+1}. 孔组中心 Y={(y1+y0)/2:g} mm，距内侧尖角 {positions[0][1]:g} mm。")
                else:
                    coords = "、".join(f"({y:g}, {distance:g})" for y, distance in positions)
                    notes.extend([f"{note}。", f"{n+1}. 孔中心（Y，距内侧理论尖角）为 {coords} mm。"])
                n += 2
            if size := p.tray.edge_break[0]:
                notes.append(f"{n}. 成形后边缘去锐 R{size:g}，展开按去锐前轮廓。")
                n += 1
        for finish in p.finishes:
            if finish["edges"] == "sheet_metal_free_corners":
                prefix = "R" if finish["type"] == "fillet" else "C"
                notes.append(f"{n}. 两自由端四处外角 {prefix}{finish['size']:g}。")
                n += 1
    faces = {"top": "顶面", "bottom": "底面", "left": "左面", "right": "右面", "front": "前面", "back": "后面"}
    mouth_notes = {}
    channels = list(counterbore_channels(p))
    for row in channels:
        if not row["opens_rim"] or row["at"] is not None:
            continue
        note = (f"Φ{row['diameter_mm']:g} 沉孔深 {row['depth_mm']:g} 从开槽前{faces[row['face']]}计，"
                "复核头部支承及外露")
        mouth_notes[note] = None
    mouth_notes.update(dict.fromkeys(_paired_mouth_notes(spec, p, channels)))
    review_notes = []
    if (p.properties.get("CADMCP_REVIEW") == "hold" or p.properties.get("CADMCP_STEP_SHA256")
            or p.properties.get("CADMCP_PDF_SHA256")):
        if p.properties.get("CADMCP_SCOPE") == "tool_clearance_trial":
            review_notes = ["仅作工具空间试验，禁止投产。"]
        else:
            review_notes = ["原图待核，禁止投产。" if p.properties.get("CADMCP_REVIEW") == "hold"
                            else "几何复核件，禁止投产。"]
        review_notes.extend(p.properties[f"CADMCP_NOTE_{i}"] for i in range(1, 8)
                            if f"CADMCP_NOTE_{i}" in p.properties)
    for f in p.shaft_features:
        if f["kind"] == "opposed_flats":
            name = "削平面" if f["step"] else "扳手平面"  # 阶梯轴末段的是定位销削边
            review_notes.append(f"对称{name}，对边 {f['across']:g}，距轴起端 {f['z0']:g}，长 {f['length']:g}。")
            if "bore_profile" in f:
                profile = f["bore_profile"]
                lip = profile[-1][1]-profile[-2][1]
                review_notes.append(f"扳手平面通至大孔端，孔口 C{lip:g}，两孔以 45° 锥面过渡。")
    custom = parameter_notes(spec.notes, p.parameters)
    for extra in _dedupe_notes([*review_notes, *mouth_notes, *custom], auto=notes):
        notes.append(f"{n}. {extra}")
        n += 1
    if spec.dimensions != "none":
        from .part import shape_pockets

        shapes = shape_pockets(p)
        if shapes:
            notes.append(f"{n}. 异形凹槽各轮廓点到零件左边、下边的距离（X, Y），mm。模型改动后须重新出图：")
            n += 1
        for number, points in shapes.values():
            notes += wrap_note(f"轮廓{number}：" + " ".join(f"({x:g},{y:g})" for x, y in points))
    if spec.fit_deviations:
        notes = [with_deviations(line) for line in notes]

    tb = {
        "name": p.title, "part_no": p.part_no, "material": p.material, "scale": scale_label(scale),
        "surface_treatment": p.surface_treatment or "",
        "mass": drawing_mass_label(p.mass_kg, decimals=2 if p.tray else 3),
        "sheet": sheet, "projection": "第一角" if spec.projection == "first_angle" else "第三角",
        # 钣金（冷轧板原表面）：其余表面不去除材料（用户确认）；出图规格显式改了其余粗糙度时按规格
        "surface_finish": ("" if p.casting.get("blank") else "cast") if p.casting else
        ("asis" if p.base_type == "sheet_metal" and spec.surface_finish == "Ra 3.2" else (spec.surface_finish or "")),
        "designer": "", "checker": "", "approver": "",
        "date": (today or date.today()).isoformat(),
    }
    tb.update(spec.title_block)
    return notes, tb


# ---------------- 轴类零件图 ----------------
def tol_text(v: float, code: str) -> str:
    from ..standards import tol_text as _t
    return _t(v, code)


_CODE = r"(?:[A-Z]{1,2}|[a-z]{1,2})\d{1,2}"
_FIT_RE = re.compile(rf"Φ(\d+(?:\.\d+)?)({_CODE})(?![\d(])(?:/({_CODE})(?![\d(]))?")


def with_deviations(text: str) -> str:
    """孔标注、孔表、技术要求等文字中的配合代号补全极限偏差（GB/T 1800.2 查表；表外不变，由 D032 报出）：
    Φ60H7 → Φ60H7(+0.030/0)；配合 Φ20H7/k6 → Φ20H7(+0.021/0)/k6(+0.015/+0.002)。"""
    from ..standards import fit_text

    def full(m):
        d, first, second = float(m.group(1)), m.group(2), m.group(3)
        out = fit_text(d, first)
        return out + "/" + fit_text(d, second).removeprefix(f"Φ{d:g}") if second else out
    return _FIT_RE.sub(full, text)
