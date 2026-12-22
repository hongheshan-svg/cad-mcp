"""从图纸/模型里的文字中提取工程信息：技术要求条目、未注公差、粗糙度、配合、材料、热处理、编号格式。"""
from __future__ import annotations

import re
from collections.abc import Iterable

from .. import general_tolerances
from ..materials import MATERIALS

_NUMBERING = re.compile(r"^\s*(?:\d{1,2}|[一二三四五六七八九十]{1,3})\s*[.、．)）]\s*")
_HEADINGS = {"技术要求", "技术要求:", "技术要求：", "TECHNICAL REQUIREMENTS", "NOTES", "NOTES:"}
_TECHNICAL_TERMS = re.compile(
    r"公差|倒角|圆角|未注|未标注|毛刺|锐边|倒钝|表面|粗糙度|热处理|硬度|镀|喷|钝化|"
    r"淬|退火|回火|调质|渗碳|渗氮|时效|发黑|发蓝|除锈|防锈|焊|锻|铸|磨|抛光|光滑|"
    r"同轴|平行|垂直|平面度|直线度|圆度|配合|螺纹|装配|组装|清理|清洗|密封|润滑|"
    r"加工|检验|检测|抽检|不允许|不得|GB/?T\s*\d|ISO\s*\d|"
    r"\b(?:deburr|chamfer|tolerances?|roughness|hardness|weld|heat treatment|surface finish)\b", re.I)
_NOTE_HEADING = re.compile(r"^(?:技术要求|工艺要求|备注|注意事项|注|technical requirements?|notes?)\s*(?:[:：]|\n|$)", re.I)
_PROCESS_INSTRUCTION = re.compile(
    r"此面|该面|内侧|外侧|非安装|非精加工|未注|未标|"
    r"焊后|焊前|镀后|镀前|打标|激光刻|去除毛刺|去毛刺|不得|禁止|"
    r"\b(?:deburr|do not|before coating|after welding)\b", re.I)

MATE_ACTION = re.compile(r"(?<!装)配作|配做|配钻|配铰|配磨|配合制作|拧入|轻松放入")

ISO_TOL = re.compile(r"ISO\s*2768\s*[-—–]?\s*([fmcv])(?![a-z])", re.I)
ISO_GEO = re.compile(r"ISO\s*2768\s*[-—–]?\s*[fmcv]([HKL])(?![A-Za-z])")
RA = re.compile(r"Ra\s*[=:]?\s*(\d+(?:\.\d+)?)")
# 配合：直径数字紧跟公差带代号（20H7、Φ30h6、40H7/g6）；不带前置数字的 M8 是螺纹
FIT = re.compile(r"(?<![A-Za-z0-9_.-])(\d+(?:\.\d+)?)[ \t]*((?:[A-HJ-NP-Z]|JS|ZA|ZB|ZC)\d{1,2}|(?:[a-hj-np-z]|js|za|zb|zc)\d{1,2})"
                 r"(?:\s*/\s*((?:[a-hj-np-z]|js)\d{1,2}))?(?![\w.]|[ \t]*/[ \t]*\d)")
_HEX_DATA_LINE = re.compile(r"\s*(?:[0-9A-Fa-f]{4}[ \t]+){3,}[0-9A-Fa-f]{4}[ \t]*[\\\"']*[ \t]*")
HEAT = re.compile(r"调质|淬火|回火|正火|退火|渗碳|渗氮|氮化|高频|表面淬火|时效|发黑|发蓝|镀锌|镀铬|镀镍|阳极氧化|"
                  r"硬质阳极|喷砂|喷塑|喷漆|钝化|磷化|\d{2}\s*[~～-]\s*\d{2}\s*HRC|HRC\s*\d{2}|\d{3}\s*[~～-]\s*\d{3}\s*HB[WS]?")
CHAMFER = re.compile(r"未(?:标)?注倒角\s*[为按]?\s*C\s*(0(?:\.\d+)?|[1-9]\d*(?:\.\d+)?)(?![\d.]|,\d)")
FILLET = re.compile(r"未注(?:轴肩)?圆角\s*[为按]?\s*R\s*(\d+(?:\.\d+)?)")
_MATERIAL_EXTRA = re.compile(
    r"(?<![A-Za-z0-9])(Q2[0-9]{2}[A-E]?|Q345[A-E]?|Q355[A-E]?|[1-6]?[0-9]#|[1-6][05]Mn|[2-4]0Cr(?:Mo|MnTi|NiMo)?|"
    r"GCr15|65Mn|60Si2Mn|Cr12(?:MoV)?|SKD11|SKD61|S45C|SCM440|SUS?3[01][0-9]L?|SUS4[0-4][0-9]|"
    r"A[LI]?[ -]?[2567]0[0-9]{2}(?:-T[0-9]+)?|HT[1-3][05]0|QT[4-8][05]0-[0-9]{1,2}|ZG[0-9]{3}-[0-9]{3}|ZL1[0-9]{2}|"
    r"H62|H59|QSn[0-9.-]+|POM|PA66?|PEEK|UHMW-?PE|PTFE|ABS|PC|nylon|尼龙|聚甲醛)(?![A-Za-z0-9])", re.I)


def clean_mtext(text: str) -> str:
    """去掉 DXF MTEXT 和 SolidWorks 注释里的格式码，保留文字。"""
    text = re.sub(r"\\[Pp]", "\n", text)
    text = re.sub(r"\\[ACFfHQTWLlOoKk][^;\\]*;?", "", text)
    text = re.sub(r"\\S([^;^]*)\^([^;]*);", r"\1/\2", text)
    text = re.sub(r"<[^<>]{1,40}>", "", text)  # SolidWorks <MOD-DIAM> 等
    text = text.replace("%%c", "Φ").replace("%%C", "Φ").replace("%%d", "°").replace("%%p", "±").replace("{", "").replace("}", "")
    return text


def note_lines(texts: Iterable[str]) -> list[str]:
    """把注释拆成单条技术要求（去编号、去标题），保持原文。"""
    out = []
    for text in texts:
        for line in clean_mtext(str(text)).splitlines():
            line = re.sub(r"\s+", " ", line).strip()
            if not line or line.upper() in _HEADINGS:
                continue
            stripped = _NUMBERING.sub("", line).strip()
            if len(stripped) >= 4 and re.search(r"[\u4e00-\u9fffA-Za-z]", stripped):
                out.append(stripped)
    return out


def technical_note_lines(texts: Iterable[str]) -> list[str]:
    """Propose engineering notes from PDF text while retaining all raw corpus text.

    PDF readers also return title cells, company names and project identifiers;
    their repetition alone does not make them reusable technical requirements.
    """
    return [line for line in note_lines(texts) if _TECHNICAL_TERMS.search(line) or MATE_ACTION.search(line)]


def manufacturing_note(text: str) -> bool:
    """Recognize note blocks independently of drawing titles and material values."""
    cleaned = clean_mtext(text).strip()
    if heading := _NOTE_HEADING.match(cleaned):
        return bool(cleaned[heading.end():].strip())
    if MATE_ACTION.search(cleaned):
        return True
    if _PROCESS_INSTRUCTION.search(cleaned):
        return bool(technical_note_lines([cleaned]) or re.search(r"打标|激光刻", cleaned))
    return any(_NUMBERING.match(line) and technical_note_lines([line]) for line in cleaned.splitlines())


def general_tolerance(text: str) -> str | None:
    rows = general_tolerances.declarations([clean_mtext(text)])
    value, status = general_tolerances.outcomes(rows, "general_tolerance")
    if status != "missing":
        return value
    if (m := ISO_TOL.search(text)) and not general_tolerances.provisional(text):
        return f"ISO 2768-{m.group(1).lower()}"
    return None


def general_geometric_tolerance(text: str) -> str | None:
    rows = general_tolerances.declarations([clean_mtext(text)])
    value, status = general_tolerances.outcomes(rows, "general_geometric_tolerance")
    if status != "missing":
        return value
    if (m := ISO_GEO.search(text)) and not general_tolerances.provisional(text):
        return f"ISO 2768-{m.group(1)}"
    return None


def roughness_values(text: str) -> list[float]:
    return [float(v) for v in RA.findall(text)]


def fits(text: str) -> list[dict]:
    rows = []
    cleaned = clean_mtext(text)
    for match in FIT.finditer(cleaned):
        line_start = cleaned.rfind("\n", 0, match.start()) + 1
        line_end = cleaned.find("\n", match.end())
        line = cleaned[line_start:line_end if line_end >= 0 else len(cleaned)]
        if _HEX_DATA_LINE.fullmatch(line):
            continue
        size, zone, shaft = match.groups()
        if any(not re.fullmatch(r"01|0|[1-9]|1[0-8]", re.search(r"\d+$", item).group()) for item in (zone, shaft) if item):
            continue
        if ((zone[0].lower() in {"c", "r", "x"} or zone.startswith("M")) and not shaft
                and not re.search(r"[ΦϕØø⌀][ \t]*$", cleaned[max(0, match.start() - 8):match.start()])):
            continue
        try:
            d = float(size)
        except ValueError:
            continue
        if not 1 <= d <= 2000:
            continue
        row = {"d": d, "zone": zone}
        if shaft:
            row["pair"] = f"{zone}/{shaft}"
        rows.append(row)
    return rows


def materials(text: str) -> list[str]:
    found = []
    for name in MATERIALS:
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9#-])", text, re.I):
            found.append(name)
    for m in _MATERIAL_EXTRA.findall(text):
        found.append(normalize_material(m))
    return list(dict.fromkeys(found))


def normalize_material(name: str) -> str:
    n = re.sub(r"\s+", "", str(name)).upper()
    n = {"45": "45#", "C45": "45#", "SUS304": "SUS304", "304": "SUS304", "A3": "Q235",
         "聚甲醛": "POM", "NYLON": "PA6", "尼龙": "PA6"}.get(n, n)
    n = re.sub(r"^A[LI]?[ -]?(\d{4})", r"AL\1", n)
    return n


def heat_treatments(text: str) -> list[str]:
    return [re.sub(r"\s+", "", m) for m in HEAT.findall(text)]


def chamfer_notes(text: str) -> list[float]:
    return [float(v) for v in CHAMFER.findall(text)]


def fillet_notes(text: str) -> list[float]:
    return [float(v) for v in FILLET.findall(text)]


def code_shape(code: str) -> str:
    """编号格式：数字 → 9、字母 → A，其余原样（如 GW-2024-0013 → AA-9999-9999）。"""
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", code.strip()))
