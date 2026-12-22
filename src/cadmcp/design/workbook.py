"""读 Excel 工艺表（.xlsx/.xlsm 只用标准库，.xls 见 workbook_xls.py）：单元格原文、表结构和“候选工序行”。

只搬运表里写了什么，不判断哪行是工序、前后顺序如何；读不了的逐项写明。宏不执行，公式不计算。
锚点为 <工作表名>!<单元格>，工作表名原样使用（单元格号里没有 !，按最后一个 ! 拆分）。"""
from __future__ import annotations

import datetime as dt
import io
import json
import math
import posixpath
import re
import unicodedata
import zlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

MAX_FILE = 50 * 2**20
MAX_PART = 32 * 2**20
MAX_TOTAL = 128 * 2**20
MAX_RATIO = 200
MAX_ENTRIES = 5000
MAX_SHEETS = 64
MAX_CELLS = 200_000
MAX_ANCHORS = 20_000
MAX_MERGES = 5000
MAX_MERGE_AREA = 200_000
MAX_TEXT = 1000
SEGMENT_CHARS = 16_000
LOOK = "图片和图示不做文字识别，请 AI 查看原图或由人补充"
ORDER_NOTE = "行的先后顺序不代表工序前置关系；只有工序号列和前置列单独给出（sequence），含义须由客户或工程师确认。"
ANCHOR_NOTE = "锚点写法：F<文件号>#<工作表名>!<单元格>；merged=true 的值来自合并单元格，cell 是合并区左上角。"


class Unreadable(ValueError):
    pass


# ---------------- 包和 XML ----------------
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _kids(node: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in node if _local(c.tag) == name]


def _kid(node: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in node if _local(c.tag) == name), None)


def _all(node: ET.Element, name: str):
    return (c for c in node.iter() if _local(c.tag) == name)


def _on(value: str | None) -> bool:
    return value in ("1", "true", "on")


class _Package:
    def __init__(self, archive: ZipFile):
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise Unreadable("压缩包内文件过多")
        self.archive = archive
        self.info = {i.filename: i for i in infos}
        if len(self.info) != len(infos):
            raise Unreadable("压缩包内有重名文件")
        self.used = 0

    def xml(self, name: str) -> ET.Element:
        info = self.info.get(name)
        if info is None:
            raise Unreadable(f"缺少部件 {name}")
        if info.flag_bits & 1:
            raise Unreadable("压缩包已加密，请去掉密码后另存")
        if info.file_size > MAX_PART or self.used + info.file_size > MAX_TOTAL:
            raise Unreadable(f"部件 {name} 解压后超过大小上限")
        if info.file_size > 1 << 20 and info.file_size > MAX_RATIO * max(info.compress_size, 1):
            raise Unreadable(f"部件 {name} 压缩比异常（疑似压缩炸弹）")
        with self.archive.open(info) as stream:
            raw = stream.read(info.file_size + 1)
        self.used += len(raw)
        if b"\x00" in raw or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
            raise Unreadable(f"部件 {name} 含 DTD/ENTITY 或非 UTF-8 编码，拒绝读取")
        return ET.fromstring(raw.decode("utf-8-sig"))

    def rels(self, part: str) -> dict[str, tuple[str, str | None]]:
        """部件的关系表：id → (类型末段, 包内路径；外部链接为 None)。"""
        folder, name = posixpath.split(part)
        path = posixpath.join(folder, "_rels", name + ".rels")
        if path not in self.info:
            return {}
        out: dict[str, tuple[str, str | None]] = {}
        for rel in self.xml(path):
            ident, kind, target = rel.get("Id"), rel.get("Type", "").rsplit("/", 1)[-1], rel.get("Target", "")
            if not ident or ident in out:
                raise Unreadable(f"{path} 的关系 id 缺失或重复")
            if rel.get("TargetMode", "Internal") != "Internal":
                out[ident] = (kind, None)
                continue
            full = posixpath.normpath(target[1:] if target.startswith("/") else posixpath.join(folder, target))
            if "\\" in full or full.startswith(("/", "..")):
                raise Unreadable(f"{path} 的目标越出压缩包：{target}")
            out[ident] = (kind, full)
        return out


# ---------------- 单元格 ----------------
def column_name(index: int) -> str:
    out = ""
    while index:
        index, rest = divmod(index - 1, 26)
        out = chr(65 + rest) + out
    return out


_REF = re.compile(r"^\$?([A-Z]{1,3})\$?([0-9]{1,7})$")


def _position(ref: str) -> tuple[int, int]:
    match = _REF.match(ref)
    if not match:
        raise Unreadable(f"单元格号不合法：{ref!r}")
    col = 0
    for ch in match[1]:
        col = col * 26 + ord(ch) - 64
    row = int(match[2])
    if not 1 <= row <= 1_048_576 or col > 16_384:
        raise Unreadable(f"单元格号超出范围：{ref}")
    return row, col


def _rich(node: ET.Element) -> tuple[str, bool]:
    """共享/内联字符串的文字（忽略拼音注音）和是否有带删除线的片段。"""
    texts, struck = [], False
    for child in node:
        name = _local(child.tag)
        if name == "t":
            texts.append(child.text or "")
        elif name == "r":
            texts.extend(t.text or "" for t in _kids(child, "t"))
            props = _kid(child, "rPr")
            strike = None if props is None else _kid(props, "strike")
            struck = struck or (strike is not None and strike.get("val", "1") not in ("0", "false"))
    return _unescape("".join(texts)), struck


def _unescape(text: str) -> str:
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), text)


_DATE_IDS = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
_BUILTIN = {1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%", 11: "0.00E+00", 49: "@"}
_BUILTIN_DATE = {18: "h:mm", 19: "h:mm:ss", 20: "h:mm", 21: "h:mm:ss", 45: "mm:ss", 46: "[h]:mm:ss", 47: "mm:ss"}


def _is_date(code: str) -> bool:
    if re.search(r"\[(h+|m+|s+)\]", code, re.I):
        return True
    bare = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|[_*].', "", code.split(";")[0])
    if re.search(r"[0#?]", bare) and not re.search(r"[ydh]|:", bare, re.I):
        return False
    return bool(re.search(r"[ymdhs]", bare.replace("General", ""), re.I))


def _general(number: float) -> str:
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return format(number, ".12g")


def _formatted(number: float, code: str) -> str:
    """按数字格式生成显示文字；不认识的格式退回常规写法。格式里的文字（单位）保留。"""
    sections = re.findall(r'(?:"[^"]*"|\\.|\[[^\]]*\]|[^;])+', code) or ["General"]
    section, value = sections[0], number
    if number < 0 and len(sections) > 1:
        section, value = sections[1], -number
    elif number == 0 and len(sections) > 2:
        section = sections[2]
    tokens = re.findall(r'"[^"]*"|\\.|\[[^\]]*\]|[_*].|General|[0#?][0#?,.]*(?:E[+-]0+)?|.', section)
    out, seen = [], False
    percent = "%" in [t for t in tokens]
    for token in tokens:
        if token == "General":
            out.append(_general(value))
            seen = True
        elif token[0] in "0#?":
            if "E" in token or seen:
                return _general(number)
            body = token.rstrip(",")
            scaled = value * (100 if percent else 1) / 1000 ** (len(token) - len(body))
            whole, _, frac = body.partition(".")
            places = len(re.findall(r"[0#?]", frac))
            text = format(scaled, f"{',' if ',' in whole else ''}.{places}f")
            optional = places - len(frac.rstrip("#"+",")) if frac.endswith("#") else 0
            for _ in range(max(optional, 0)):
                text = text[:-1] if text.endswith("0") else text
            out.append(text.rstrip("."))
            seen = True
        elif token.startswith('"'):
            out.append(token[1:-1])
        elif token.startswith("\\"):
            out.append(token[1])
        elif token.startswith("[$"):
            out.append(token[2:-1].split("-")[0])
        elif token.startswith(("[", "_", "*")):
            continue
        elif token == "@":
            out.append(_general(value))
        else:
            out.append(token)
    return "".join(out).strip() if seen or len(out) else _general(number)


def _date(number: float, code: str, date1904: bool) -> str:
    if re.search(r"\[(h+|m+|s+)\]", code, re.I):
        total = round(number * 86400)
        return f"{total // 3600}:{total % 3600 // 60:02}:{total % 60:02}"
    bare = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code.split(";")[0])
    has_time = bool(re.search(r"[hs]", bare, re.I))
    has_date = bool(re.search(r"[yd]", bare, re.I)) or not has_time
    if number < 0:
        raise OverflowError("负的日期序列号")
    seconds = round(number * 86400)
    days, rest = divmod(seconds, 86400)
    clock = f"{rest // 3600:02}:{rest % 3600 // 60:02}:{rest % 60:02}"
    if not has_date:
        return clock
    if not date1904 and days == 60:
        day = "1900-02-29"  # Excel 沿用的不存在日期
    else:
        epoch = dt.date(1904, 1, 1) if date1904 else dt.date(1899, 12, 31 if days < 60 else 30)
        day = (epoch + dt.timedelta(days=days)).isoformat()
    return f"{day} {clock}" if has_time and rest else day


def _format(ident: int, code: str, custom: bool) -> tuple[str, bool]:
    """数字格式号和格式代码 → (格式代码, 是否日期)。"""
    if ident in _DATE_IDS and not custom:
        return _BUILTIN_DATE.get(ident, "yyyy-mm-dd h:mm" if ident == 22 else "yyyy-mm-dd"), True
    return code, _is_date(code)


def _styles(package: _Package, part: str | None) -> list[tuple[str, bool, bool, str | None]]:
    """单元格样式号 → (格式代码, 是否日期, 是否删除线, 填充色标识；无填充或白色为 None)。"""
    if not part:
        return []
    root = package.xml(part)
    codes = dict(_BUILTIN)
    if (formats := _kid(root, "numFmts")) is not None:
        codes.update({int(f.get("numFmtId")): f.get("formatCode", "General") for f in _kids(formats, "numFmt")})
    custom = set() if formats is None else {int(f.get("numFmtId")) for f in _kids(formats, "numFmt")}
    fonts = []
    if (node := _kid(root, "fonts")) is not None:
        for font in _kids(node, "font"):
            strike = _kid(font, "strike")
            fonts.append(strike is not None and strike.get("val", "1") not in ("0", "false"))
    fills: list[str | None] = []
    if (node := _kid(root, "fills")) is not None:
        for fill in _kids(node, "fill"):
            pattern, gradient = _kid(fill, "patternFill"), _kid(fill, "gradientFill")
            key = "渐变" if gradient is not None else None
            if pattern is not None and pattern.get("patternType", "none") not in ("none", "gray125"):
                color = _kid(pattern, "fgColor")
                key = "实心" if color is None else ",".join(f"{k}={v}" for k, v in sorted(color.attrib.items()))
                if key == "rgb=FFFFFFFF" or key == "theme=0":
                    key = None
            fills.append(key)
    out = []
    if (node := _kid(root, "cellXfs")) is not None:
        for xf in _kids(node, "xf"):
            ident, font = int(xf.get("numFmtId", 0)), int(xf.get("fontId", 0))
            code, date = _format(ident, codes.get(ident, "General"), ident in custom)
            fill = int(xf.get("fillId", 0))
            out.append((code, date, 0 <= font < len(fonts) and fonts[font], fills[fill] if 0 <= fill < len(fills) else None))
    return out


def _number(number: float, code: str, is_date: bool, date1904: bool) -> dict[str, Any]:
    if not math.isfinite(number):
        return dict(text=str(number), bad="错误值")
    if is_date:
        try:
            return dict(text=_date(number, code, date1904))
        except OverflowError:
            return dict(text=_general(number))
    return dict(text=_formatted(number, code), number=float(format(number, ".12g")))


def _cell(node: ET.Element, shared: list, styles: list, date1904: bool) -> dict[str, Any] | None:
    kind, style = node.get("t", "n"), int(node.get("s", 0))
    code, is_date, struck = styles[style][:3] if 0 <= style < len(styles) else ("General", False, False)
    formula, raw = _kid(node, "f"), _kid(node, "v")
    text = None if raw is None else raw.text
    out: dict[str, Any] = {}
    if kind == "inlineStr":
        inline = _kid(node, "is")
        out["text"], rich = _rich(inline) if inline is not None else ("", False)
        struck = struck or rich
    elif formula is not None and (raw is None or (not text and kind != "str")):
        source = formula.text or "（共享公式）"
        out.update(text=f"〔公式无缓存值，未计算：={source}〕", bad="公式无缓存值")
    elif text is None:
        if kind != "str" or raw is None:
            return None
        out["text"] = ""
    elif kind == "s":
        out["text"], rich = shared[int(text)]
        struck = struck or rich
    elif kind == "str":
        out["text"] = _unescape(text)
    elif kind == "b":
        out["text"] = "TRUE" if _on(text) else "FALSE"
    elif kind == "e":
        out.update(text=text, bad="错误值")
    elif kind == "d":
        out["text"] = text.replace("T", " ")
    else:
        out.update(_number(float(text), code, is_date, date1904))
    out["text"] = out["text"].strip()
    if not out["text"] and formula is None:
        return None
    if len(out["text"]) > MAX_TEXT:
        out.update(text=out["text"][:MAX_TEXT] + "…", cut=True)
    if formula is not None:
        out["formula"] = True
    if struck:
        out["struck"] = True
    return out


def _merge(boxes) -> tuple[list[tuple[int, int, int, int]], int]:
    """(采用的合并区域, 超限没处理的个数)。"""
    merges, skipped, area = [], 0, 0
    for r1, c1, r2, c2 in boxes:
        size = (r2 - r1 + 1) * (c2 - c1 + 1)
        if len(merges) >= MAX_MERGES or size <= 0 or area + size > MAX_MERGE_AREA:
            skipped += 1
            continue
        area += size
        merges.append((r1, c1, r2, c2))
    return merges, skipped


_DRAWN = {"pic": "图片", "sp": "形状/文本框", "cxnSp": "形状/文本框", "graphicFrame": "图表或图示"}


def _drawn(node: ET.Element, place: str | None = None):
    """绘图部件里的对象：(类别, 左上角所在单元格)。同一对象的新旧两种写法只算一次。"""
    for child in node:
        name = _local(child.tag)
        if name == "AlternateContent":
            yield from _drawn(child[0] if len(child) else child, place)
        elif name in ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor"):
            start = _kid(child, "from")
            col, row = (None if start is None else _kid(start, key) for key in ("col", "row"))
            yield from _drawn(child, None if col is None or row is None else f"{column_name(int(col.text) + 1)}{int(row.text) + 1}")
        elif name == "grpSp":
            yield from _drawn(child, place)
        elif name in _DRAWN:
            yield _DRAWN[name], place


def _spots(objects: list[tuple[str, str | None]]) -> list[str]:
    """没读取的对象按类别汇总，写明左上角在哪些单元格。"""
    out = []
    for label in dict.fromkeys(x[0] for x in objects):
        places = [x[1] or "位置不明" for x in objects if x[0] == label]
        out.append(f"{len(places)} 个{label}（{'、'.join(map(str, _capped(list(dict.fromkeys(places)))))}）")
    return out


def _sheet(package: _Package, part: str, shared: list, styles: list, date1904: bool,
           budget: int) -> dict[str, Any]:
    root = package.xml(part)
    cells: dict[tuple[int, int], dict] = {}
    objects: list[tuple[str, str | None]] = []
    inline = "xl/richData/richValueRel.xml" in package.info
    hidden_rows: set[int] = set()
    fills: dict[tuple[int, int], str] = {}
    truncated = False
    data = _kid(root, "sheetData")
    number = 0
    for row in (_kids(data, "row") if data is not None else []):
        number = int(row.get("r", number + 1))
        if _on(row.get("hidden")):
            hidden_rows.add(number)
        col = 0
        for node in _kids(row, "c"):
            r, col = _position(node.get("r")) if node.get("r") else (number, col + 1)
            style = int(node.get("s", 0))
            if 0 <= style < len(styles) and styles[style][3] and len(fills) < MAX_CELLS:
                fills[r, col] = styles[style][3]
            formula = _kid(node, "f")
            if (inline and node.get("vm")) or (formula is not None and "DISPIMG(" in (formula.text or "")):
                objects.append(("单元格内嵌图片", f"{column_name(col)}{r}"))
            if (cell := _cell(node, shared, styles, date1904)) is None:
                continue
            if len(cells) >= budget:
                truncated = True
                break
            cells[r, col] = cell
        if truncated:
            break
    hidden_cols = []
    if (cols := _kid(root, "cols")) is not None:
        hidden_cols = [(int(c.get("min")), int(c.get("max"))) for c in _kids(cols, "col") if _on(c.get("hidden"))]
    boxes = []
    if (node := _kid(root, "mergeCells")) is not None:
        for merge in _kids(node, "mergeCell"):
            first, _, last = merge.get("ref", "").partition(":")
            boxes.append((*_position(first), *_position(last or first)))
    merges, skipped = _merge(boxes)
    other = []
    if _kid(root, "oleObjects") is not None:
        other.append("嵌入对象")
    if _kid(root, "controls") is not None:
        other.append("控件")
    if _kid(root, "picture") is not None:
        other.append("背景图片")
    if _kid(root, "legacyDrawingHF") is not None:
        other.append("页眉页脚图片")
    comments = {}
    for kind, target in package.rels(part).values():
        if target is None:
            continue
        if kind == "comments":
            listing = _kid(package.xml(target), "commentList")
            for item in (_kids(listing, "comment") if listing is not None else []):
                body = _kid(item, "text")
                if body is not None and (text := _rich(body)[0].strip()):
                    comments[_position(item.get("ref", ""))] = text[:MAX_TEXT]
        elif kind == "drawing":
            found = list(_drawn(package.xml(target)))
            objects += found
            if not found:
                other.append("绘图对象")
    unread = _spots(objects) + other
    conditional = _kid(root, "conditionalFormatting") is not None
    return dict(cells=cells, fills=fills, conditional=conditional, hidden_rows=hidden_rows, hidden_cols=hidden_cols, merges=merges,
                merges_skipped=skipped, comments=comments, unread=unread, truncated=truncated)


def _load(data: bytes) -> dict[str, Any]:
    if not data.startswith(b"PK"):
        raise Unreadable("文件已损坏，或内容不是 Excel 工作簿（如网页、文本改了扩展名）；请用 Excel/WPS 打开后另存为 xlsx")
    with ZipFile(io.BytesIO(data)) as archive:
        package = _Package(archive)
        books = [t for kind, t in package.rels("").values() if kind == "officeDocument" and t]
        if len(books) != 1:
            raise Unreadable("不是 Excel 工作簿（没有工作簿主部件）")
        book = package.xml(books[0])
        if _local(book.tag) != "workbook":
            raise Unreadable("不是 Excel 工作簿")
        props = _kid(book, "workbookPr")
        date1904 = props is not None and _on(props.get("date1904"))
        rels = package.rels(books[0])
        parts = {kind: target for kind, target in rels.values()}
        shared = []
        if parts.get("sharedStrings"):
            shared = [_rich(si) for si in _kids(package.xml(parts["sharedStrings"]), "si")]
        styles = _styles(package, parts.get("styles"))
        listing = _kid(book, "sheets")
        entries = [] if listing is None else _kids(listing, "sheet")
        if not entries or len(entries) > MAX_SHEETS:
            raise Unreadable(f"工作表数须为 1 到 {MAX_SHEETS}，实际 {len(entries)}")
        sheets, total = [], 0
        for entry in entries:
            name = entry.get("name", "")
            link = next((v for k, v in entry.attrib.items() if k.endswith("}id")), None)
            kind, target = rels.get(link, ("", None))
            state = entry.get("state", "visible")
            if not name or any(s["name"] == name for s in sheets):
                raise Unreadable("工作表名缺失或重复")
            if kind != "worksheet" or target is None:
                sheets.append(dict(name=name, state=state, skipped=f"{kind or '未知'} 类型工作表未读取"))
                continue
            sheet = _sheet(package, target, shared, styles, date1904, MAX_CELLS - total)
            total += len(sheet["cells"])
            sheets.append(dict(name=name, state=state, **sheet))
        names = set(package.info)
        notes = []
        if any(n.endswith("vbaProject.bin") for n in names):
            notes.append("含宏，未执行、未读取")
        if "xl/cellimages.xml" in names or any(n.startswith("xl/richData/") for n in names):
            notes.append("含单元格内嵌图片，内容未读取")
        external = any(kind == "externalLink" for kind, _ in rels.values())
        return dict(sheets=sheets, date1904=date1904, notes=notes, external=external)


# ---------------- 数值 ----------------
_SEP = r"[·.*•⋅]?"
_UNIT = (rf"(?:(?i:kgf|kg{_SEP}f){_SEP}cm|(?i:kgf|kg{_SEP}f)|公斤力|N{_SEP}m(?!m)|次/(?:分钟|分|min)|件/(?:小时|h)|"
         r"(?i:mpa|kpa)|Pa|(?i:bar|rpm)|r/min|L/min|°C|℉|°|%|mm/s|m/s|mm|cm|μm|um|kg|g|ms|(?i:min|sec)|"
         r"kN|kW|N|W|V|A|J|Hz|分钟|分|小时|毫秒|秒|毫米|厘米|公斤|度|人|次|圈|件|m|s|h)")
_NUM = r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?"
_OPS = {"≤": "≤", "<=": "≤", "不超过": "≤", "不大于": "≤", "最大": "≤", "max": "≤", "<": "<", "小于": "<",
        "≥": "≥", ">=": "≥", "不低于": "≥", "不少于": "≥", "不小于": "≥", "最小": "≥", "min": "≥", ">": ">",
        "大于": ">", "超过": ">", "高于": ">", "低于": "<",
        "不高于": "≤", "至多": "≤", "不多于": "≤", "至少": "≥", "不低": "≥", "约": "≈", "≈": "≈", "=": "="}
_OP = "|".join(re.escape(k) for k in sorted(_OPS, key=len, reverse=True))
_TAILS = {"以内": "≤", "以下": "≤", "以上": "≥", None: None}
_LABEL = r"(?:(?P<label>[\u4e00-\u9fff]+?|[A-Za-z]+(?=\s*[:=]))\s*[:=]?\s*)??"
_SPREAD = (rf"(?:(?:±\s*(?P<pm>{_NUM}))|(?:\+(?P<up>\d+(?:\.\d+)?)\s*/\s*-(?P<down>\d+(?:\.\d+)?))|"
           rf"(?:(?:~|～|-|—|–|至|到)\s*(?P<b>{_NUM})))?")
_VALUE = re.compile(rf"^{_LABEL}(?P<op>{_OP})?\s*(?P<a>{_NUM})\s*(?P<u1>{_UNIT})?\s*"
                    rf"{_SPREAD}\s*(?P<u2>{_UNIT})?\s*(?P<tail>以内|以下|以上)?[。.]?$")
# 句子里任意位置的数值；紧跟在字母后的数字（M8、OP10、F1）是代号，不算数值
_FIND = re.compile(rf"(?:(?P<op>{_OP})\s*)?(?<![A-Za-z0-9_.])(?P<a>(?:(?<![\d)\]])[-+])?\d+(?:,\d{{3}})*(?:\.\d+)?)"
                   rf"\s*(?:(?P<u1>{_UNIT})(?![A-Za-z]))?\s*{_SPREAD}\s*(?:(?P<u2>{_UNIT})(?![A-Za-z]))?"
                   rf"\s*(?P<tail>以内|以下|以上)?")
_ALIASES = {"秒": "s", "sec": "s", "分钟": "min", "分": "min", "小时": "h", "毫秒": "ms", "毫米": "mm", "厘米": "cm",
            "公斤": "kg", "um": "μm", "度": "°", "件/小时": "件/h", "次/分钟": "次/分", "次/min": "次/分",
            "r/min": "rpm", "公斤力": "kgf"}
_CASED = {"mpa": "MPa", "kpa": "kPa", "bar": "bar", "rpm": "rpm", "min": "min", "sec": "s"}
# 量纲和到基准单位的精确系数。1 kgf = 9.80665 N（标准重力加速度，1901 年 CGPM 定义值）
_SCALE = {"s": ("时间", 1.0), "ms": ("时间", 0.001), "min": ("时间", 60.0), "h": ("时间", 3600.0),
          "N": ("力", 1.0), "kN": ("力", 1000.0), "kgf": ("力", 9.80665),
          "Pa": ("压强", 1.0), "kPa": ("压强", 1000.0), "MPa": ("压强", 1_000_000.0), "bar": ("压强", 100_000.0),
          "N·m": ("力矩", 1.0), "kgf·cm": ("力矩", 0.0980665),
          "μm": ("长度", 0.001), "mm": ("长度", 1.0), "cm": ("长度", 10.0), "m": ("长度", 1000.0),
          "g": ("质量", 0.001), "kg": ("质量", 1.0)}
KGF_NOTE = "1 kgf = 9.80665 N（标准重力加速度定义值）"


def unit_name(unit: str | None) -> str:
    """单位写法归一（只合并同一单位的不同写法，不换算）。"""
    text = unicodedata.normalize("NFKC", unit or "").strip()
    if re.fullmatch(r"N[·.*•⋅ ]?m", text):
        return "N·m"
    if found := re.fullmatch(r"(?i:kgf|kg[·.*•⋅ ]?f)([·.*•⋅ ]?cm)?", text):
        return "kgf·cm" if found[1] else "kgf"
    text = _CASED.get(text.casefold(), text)
    return _ALIASES.get(text, text)


def convert(value: float, unit: str, target: str) -> float | None:
    """同量纲单位之间的精确换算；不能换算返回 None。"""
    a, b = _SCALE.get(unit), _SCALE.get(target)
    if a and b and a[0] == b[0]:
        return value * a[1] / b[1]
    return None


# 表头末尾不带括号时也认的单位（单个字母的电学单位等容易误认，不在内）
_SUFFIX_UNIT = (rf"(?:(?i:kgf|kg{_SEP}f){_SEP}cm|(?i:kgf)|公斤力|N{_SEP}m|次/分钟|次/分|(?i:mpa|kpa|bar|rpm)|"
                r"°C|%|mm|cm|kg|(?i:min|sec)|kN|分钟|秒|毫米|N|s)")


def header_unit(header: str) -> str | None:
    """表头里写明的单位：括号内、斜杠或逗号之后、或紧跟在表头文字末尾。没有就是没有。"""
    text = unicodedata.normalize("NFKC", header).strip()
    for found in [*reversed(re.findall(r"[(\[【]\s*(?:单位\s*[:]?\s*)?([^()\[\]【】]+?)\s*[)\]】]", text)),
                  *re.findall(r"(?:[,/]|单位\s*:)\s*([^,/()]+)$", text)]:
        if re.fullmatch(_UNIT, found.strip()):
            return unit_name(found.strip())
    tail = re.search(rf"(?:[\u4e00-\u9fff]\s*|\s)({_SUFFIX_UNIT})$", text)
    return unit_name(tail[1]) if tail else None


def ambiguous_comma(text: str) -> str | None:
    """半角逗号夹在数字间且不是千分位写法（如 0,5）：欧式小数还是两个数分不清。"""
    found = re.search(r"(?<![\d.,])(?:0,\d+|\d+,(?:\d{1,2}|\d{4,}))(?![\d,])", text)
    return found[0] if found else None


def _value(g: dict, header: str | None) -> dict[str, Any] | None:
    number = lambda key: float(g[key].replace(",", ""))
    units = {unit_name(u) for u in (g["u1"], g["u2"]) if u}
    if len(units) > 1:
        return None
    a = number("a")
    op = _OPS.get(g["op"]) or _TAILS[g["tail"]]
    row: dict[str, Any] = {}
    if g["pm"]:
        d = abs(number("pm"))
        row.update(nominal=a, min=round(a - d, 9), max=round(a + d, 9), op="±")
    elif g["up"]:
        row.update(nominal=a, min=round(a - number("down"), 9), max=round(a + number("up"), 9), op="偏差")
    elif g["b"]:
        b = number("b")
        if b < a:
            return None
        row.update(min=a, max=b, op="范围")
    elif op in ("≤", "<"):
        row.update(max=a, op=op)
    elif op in ("≥", ">"):
        row.update(min=a, op=op)
    else:
        row.update(nominal=a, **({"op": op} if op else {}))
    if units:
        row.update(unit=units.pop(), unit_source="单元格")
        if header and header != row["unit"]:
            row["unit_conflict"] = f"表头单位为 {header}"
    elif header:
        row.update(unit=header, unit_source="表头")
    else:
        row.update(unit=None, unit_source="缺失")
    return row


def parse_value(text: str, unit_from_header: str | None = None) -> list[dict[str, Any]] | None:
    """把单元格文字解析成数值结构；任何一段解析不了就整体返回 None（只保留原文）。"""
    if ambiguous_comma(text):
        return None
    clean = unicodedata.normalize("NFKC", text).strip()
    parts = [p.strip() for p in re.split(r"[;\n。]+|,(?!\d{3})|、", clean) if p.strip()]
    if not parts or len(parts) > 12:
        return None
    out = []
    for part in parts:
        match = _VALUE.match(part)
        if not match:
            return None
        g = match.groupdict()
        if g["label"] and re.search(r"(不|超|高于|低于|少于|多于|大于|小于|至少|至多|超过)$", g["label"]):
            return None  # 比较词没认全时不当作名义值
        if (row := _value(g, unit_from_header)) is None:
            return None
        out.append(({"label": g["label"]} if g["label"] else {}) | row)
    return out


def scan_values(text: str, unit_from_header: str | None = None) -> list[dict[str, Any]]:
    """一段原文里出现的全部数值（带比较符、偏差、范围和单位），用于核对引用。"""
    clean = unicodedata.normalize("NFKC", text)
    return [row for m in _FIND.finditer(clean) if (row := _value(m.groupdict(), unit_from_header)) is not None]


# ---------------- 表结构 ----------------
_ROLE_WORDS = (  # 顺序即优先级
    ("prior", ("前置", "前道", "紧前", "上道工序", "predecessor", "prerequisite")),
    ("takt", ("节拍", "工时", "工序时间", "作业时间", "周期时间", "cycletime", "takt", "c/t")),
    ("people", ("人数", "人员", "人力", "operators", "manpower", "headcount")),
    ("inspection", ("检验", "检查", "质量要求", "品质要求", "检测要求", "inspection", "qualitycheck")),
    ("seq", ("工序号", "工序编号", "工步号", "步骤号", "序号", "opno", "operationno", "stepno", "processno")),
    ("remark", ("备注", "说明", "remark", "note", "comment")),
    ("param", ("参数", "压力", "扭矩", "力矩", "温度", "时间", "行程", "速度", "电流", "电压", "气压", "压装力", "间隙",
               "pressure", "torque", "temperature", "time", "force", "parameter", "speed", "stroke")),
    ("equipment", ("设备", "工装", "夹具", "治具", "工具", "equipment", "fixture", "tooling", "tool", "machine")),
    ("action", ("工步", "内容", "动作", "作业步骤", "操作", "作业要领", "description", "action", "content", "instruction")),
    ("name", ("工序", "工位名", "operation", "processname", "process")),
)
_EXACT = {"no": "seq", "no.": "seq", "#": "seq", "item": "seq", "step": "seq", "op": "seq", "ct": "takt",
          "作业说明": "action", "操作说明": "action"}
_KEYS = ("seq", "name", "action")
# 以下三个模式都用在去掉空白后的文字上
_TOTAL = re.compile(r"^((本(工位|工序|页|表|线)?)?(合计|小计|总计|累计|汇总|total|subtotal|sum)(工时|节拍|时间|人数)?|"
                    r"总工时|总节拍|总时间|总人数|节拍合计|工时合计|时间合计|人数合计)([:：(（].*)?$", re.I)
_SIGN = r"(编制|拟制|制表|审核|校对|批准|会签|审定|制定日期|日期)(人|者)?"
_PERSON = r"([\u4e00-\u9fff·]{0,4}|\d{2,4}[年./-]\d{1,2}([月./-]\d{1,2}日?)?|[A-Za-z.]{0,12})"
_SECTION = re.compile(r"^(附?表[\d一二三四五六七八九十]|[一二三四五六七八九十]+、|第[一二三四五六七八九十\d]+(部分|段|页)|【.+】$)")
_NOTE = re.compile(r"^(备注|注|说明)([:：]|\d|$)")
_CODE = re.compile(r"^(OP|ST|S|P)?[-_.]?\d+([-.]\d+)?$", re.I)  # 数据里的工序代号，表头里不会有
# 整格恰好是这些词才算“像表头”
_HEADER_WORDS = {w for _, words in _ROLE_WORDS for w in words} | set(_EXACT) | {
    "工序名称", "工序内容", "作业内容", "作业名称", "工步内容", "动作内容", "操作内容", "设备名称", "工装夹具", "工艺参数",
    "检验要求", "质量要求", "编号", "项目", "工位", "工位号", "工位名称", "要求", "周期", "名称", "节拍时间", "标准工时"}


def _squash(text: str) -> str:
    return re.sub(r"\s", "", text)


def _header_word(text: str) -> bool:
    bare = re.sub(r"[(\[【][^()\[\]【】]*[)\]】]|\s", "", unicodedata.normalize("NFKC", text).casefold())
    return bare in _HEADER_WORDS


def _role(header: str) -> str | None:
    text = unicodedata.normalize("NFKC", header).casefold()
    text = re.sub(r"[(\[【][^()\[\]【】]*[)\]】]|\s", "", text)
    if not text or len(text) > 20:
        return None
    if text in _EXACT:
        return _EXACT[text]
    for role, words in _ROLE_WORDS:
        if any(w in text for w in words):
            return role
    return None


class _Grid:
    def __init__(self, sheet: dict[str, Any]):
        self.cells = sheet["cells"]
        self.merged: dict[tuple[int, int], tuple[int, int, int, int]] = {}
        for box in sheet["merges"]:
            for r in range(box[0], box[2] + 1):
                for c in range(box[1], box[3] + 1):
                    self.merged[r, c] = box
        self.rows: dict[int, dict[int, dict]] = {}
        for (r, c), cell in sorted(self.cells.items()):
            if cell["text"]:
                self.rows.setdefault(r, {})[c] = cell

    def at(self, r: int, c: int) -> tuple[dict | None, tuple[int, int], bool]:
        """(单元格, 实际来源位置, 是否来自合并)。"""
        if box := self.merged.get((r, c)):
            source = box[0], box[1]
            return self.cells.get(source), source, source != (r, c)
        return self.cells.get((r, c)), (r, c), False

    def texty(self, r: int) -> bool:
        row = self.rows.get(r, {})
        return bool(row) and all("number" not in x and len(x["text"]) <= 24 for x in row.values())

    def is_header(self, r: int, after_first: bool) -> bool:
        row = self.rows.get(r, {})
        if len(row) < 2 or any("number" in x or re.fullmatch(_NUM, x["text"]) or _CODE.match(x["text"])
                               for x in row.values()):
            return False
        roles = [_role(x["text"]) for x in row.values()]
        found = {x for x in roles if x}
        if len(found) < 2 or not found & set(_KEYS) or 2 * sum(1 for x in roles if x) < len(roles):
            return False
        if not after_first:
            return True
        # 数据行里“清洗工序、清洗设备”也含关键词；第二张表须至少有一格恰好是表头词
        if not any(_header_word(x["text"]) for x in row.values()):
            return False
        return r - 1 not in self.rows or len(self.rows[r - 1]) == 1 or len(found) >= 3

    def looks_like_header(self, r: int, current: list[str]) -> bool:
        """没认出的表头：全是不带数字的短文字，且至少两格像表头词。"""
        row = self.rows.get(r, {})
        texts = [x["text"] for x in row.values()]
        if len(row) < 2 or any("number" in x or len(x["text"]) > 12 or re.search(r"\d", x["text"]) for x in row.values()):
            return False
        if texts == current:
            return False
        words = sum(_header_word(t) for t in texts)
        return words >= 2 and (bool(current) or words >= 3)

    def header_span(self, r: int, floor: int) -> list[int]:
        """以 r 为主表头行，按合并单元格向上、向下并入第二层表头。"""
        def grouped(top: int) -> bool:
            return any((box := self.merged.get((top, c))) and (box[2] > top or box[3] > box[1])
                       for c in self.rows.get(top, {}))

        above = r - 1
        if (above > floor and self.texty(above) and len(self.rows[above]) >= 2 and grouped(above)
                and not any(":" in x["text"] or "：" in x["text"] for x in self.rows[above].values())):
            return [above, r]
        below = self.rows.get(r + 1)
        if below and self.texty(r + 1):
            units = all(re.fullmatch(rf"[(（]\s*(?:单位\s*[:：]?)?\s*{_UNIT}\s*[)）]", x["text"]) for x in below.values())
            vertical = any((box := self.merged.get((r, c))) and box[2] > r for c in self.rows[r])
            spans = [box for c in self.rows[r] if (box := self.merged.get((r, c))) and box[3] > box[1]]
            horizontal = bool(spans) and all(any(b[1] <= x <= b[3] for b in spans) for x in below)
            if units or vertical or horizontal:
                return [r, r + 1]
        return [r]


def _columns(grid: _Grid, header: list[int], data_rows: list[int]) -> list[dict[str, Any]]:
    used = {c for r in [*header, *data_rows] for c in grid.rows.get(r, {})}
    for r in header:
        for c in list(grid.rows.get(r, {})):
            if box := grid.merged.get((r, c)):
                used.update(range(box[1], min(box[3], box[1] + 63) + 1))
    out = []
    for c in sorted(used):
        levels: list[str] = []
        for r in header:
            cell = grid.at(r, c)[0]
            if cell and cell["text"] and (not levels or levels[-1] != cell["text"]):
                levels.append(cell["text"])
        levels = [re.sub(r"\s+", " ", x) for x in levels]
        role = None
        if levels:
            top, leaf = _role(levels[0]), _role(levels[-1])
            role = top if top == "inspection" else leaf or top
        name = "/".join(levels) if levels else f"（无表头列 {column_name(c)}）"
        unit = header_unit(name) or next((u for x in reversed(levels) if (u := header_unit(x))), None)
        out.append(dict(col=c, header=name, role=role or "other", unit=unit))
    return out


def _blocks(grid: _Grid, columns: list[dict], data_rows: list[int]) -> list[list[dict]]:
    """并排的两张表：第一列的表头（工序号或工序名）再次出现处切开。每块各自定工序号列。"""
    cuts = [0]
    if columns and columns[0]["role"] in ("seq", "name"):
        cuts += [i for i, x in enumerate(columns) if i and x["header"] == columns[0]["header"]]
    blocks = [columns[a:b] for a, b in zip(cuts, [*cuts[1:], len(columns)])]
    for block in blocks:
        _sequence_column(grid, block, data_rows)
    return blocks


def _sequence_column(grid: _Grid, out: list[dict], data_rows: list[int]) -> None:
    # 多个序号列时，带“工序”的那列作工序号；“工序”列全是数字且没有序号列时当作工序号
    seqs = [x for x in out if x["role"] == "seq"]
    if len(seqs) > 1:
        main = next((x for x in seqs if "工序" in x["header"]), seqs[0])
        for x in seqs:
            if x is not main:
                x["role"] = "step_no"
    if not seqs:
        for x in out:
            values = [grid.rows.get(r, {}).get(x["col"]) for r in data_rows]
            values = [v for v in values if v]
            if x["role"] == "name" and values and all("number" in v for v in values):
                x["role"] = "seq"
                break


def _is_footer(texts: list[str]) -> bool:
    """签字栏：整行只有“编制/审核…”标签和跟着的人名、日期。“校对”后面跟别的内容时不算。"""
    colon = bare = 0
    after_label = False
    for text in map(_squash, texts):
        if (found := re.fullmatch(_SIGN + r"[:：](.*)", text)) and re.fullmatch(_PERSON, found[3]):
            colon, after_label = colon + 1, True
        elif re.fullmatch(_SIGN, text):
            bare, after_label = bare + 1, True
        elif not (after_label and re.fullmatch(_PERSON, text)):
            return False
    return bool(colon) or bare >= 2


def _brief(texts: list[str]) -> str:
    out = "｜".join(texts)
    return out if len(out) <= 40 else out[:40] + "…"


# ---- 换表迹象：表头用词太偏认不出时，不能静默沿用上一张表的列归类和单位 ----
_TITLE = re.compile(r"(表|清单|明细|记录|一览|台账)[一二三四五六七八九十\d]*([(（].*[)）])?$")
_BLANKISH = {"/", "-", "—", "——", "无", "na", "n/a", "待定", "tbd", "同上", "见备注", "按需", "目视", "手动", "自动",
            "随线", "待测", "待补", "不限", "见图", "按样件"}


def _numeric(cell: dict) -> bool:
    return "number" in cell or bool(_CODE.match(cell["text"])) or parse_value(cell["text"]) is not None


def _inherits(cell: dict | None, column: dict) -> bool:
    """这一格的数值会套用该列表头单位。"""
    if not cell or not column["unit"]:
        return False
    parsed = parse_value(cell["text"], column["unit"])
    return bool(parsed) and any(x.get("unit_source") == "表头" for x in parsed)


def _break_row(grid: _Grid, columns: list[dict], data_rows: list[int], header_last: int) -> tuple[int, str] | None:
    """数据区里第一处像换了另一张表的行 → (行号, 迹象)。宁可多提示。"""
    seqs = [x["col"] for x in columns if x["role"] == "seq"]
    numbers: set[int] = set()  # 此前出现过数值的列
    last, gap, seen = header_last, False, False
    head = [x["text"] for x in grid.rows.get(header_last, {}).values()]
    for index, r in enumerate(data_rows):
        row = grid.rows[r]
        texts = [x["text"] for x in row.values()]
        gap = gap or r != last + 1
        last = r
        keys = [x for c in seqs if (x := grid.at(r, c)[0]) and x["text"]]
        numbered = any("number" in x or re.match(r"[A-Za-z]{0,3}[-_.]?\d", x["text"]) for x in keys)
        squashed = _squash(texts[0])
        skipped = (texts == head or (not numbered and (_is_footer(texts) or any(_TOTAL.match(_squash(t)) for t in texts[:2])))
                   or bool(_NOTE.match(squashed)))
        if seen and not numbered and not skipped:
            later = data_rows[index + 1:]
            if len(row) == 1:
                if _TITLE.search(squashed) and later:
                    return r, "出现新的标题行"
            elif not _SECTION.match(squashed):
                plain = not any(map(_numeric, row.values()))
                # 表头里不会写“待定、目视”这类占位词：含占位词的行是数据（有工序号列时，缺号行仍按换表迹象处理）
                placeholder = any(x["text"].casefold() in _BLANKISH for x in row.values())
                if gap and (seqs or plain and not placeholder):
                    return r, "空行之后的行没有工序号"
                if any(c in seqs and c in numbers and x["text"].casefold() not in _BLANKISH for c, x in row.items()):
                    return r, "工序号列由数字变成文字"
                if plain and not placeholder and all(len(t) <= 30 for t in texts):
                    if any(_header_word(t) or header_unit(t) for t in texts):
                        return r, "整行短文字且像另一组表头"
                    for column in columns:
                        c = column["col"]
                        cell = row.get(c)
                        if not cell or cell["text"].casefold() in _BLANKISH:
                            continue
                        below = [grid.rows[n].get(c) for n in later]
                        if any(_inherits(x, column) for x in below) or (
                                c in numbers and any(x and "number" in x for x in below)):
                            return r, "数值列变成文字后又出现数值"
        numbers |= {c for c, x in row.items() if "number" in x or _inherits(x, next(
            (k for k in columns if k["col"] == c), {"unit": None}))}
        if len(row) > 1:
            gap, seen = False, seen or not skipped
    return None


def _tables(grid: _Grid, sheet: str, hidden_rows: set[int], hidden_cols, first_id: int):
    """按表头把工作表切成表块。返回 (表块, 候选行)。

    数据区（表头之后到下一个表头之前）的每一行，要么进候选行，要么进 skipped 并写明原因。"""
    starts: list[tuple[list[int], bool]] = []
    floor = 0
    current: list[str] = []
    for r in sorted(grid.rows):
        if r <= floor:
            continue
        if grid.is_header(r, bool(starts)):
            header, known = grid.header_span(r, floor), True
        elif grid.looks_like_header(r, current):
            header, known = [r], False
        else:
            continue
        starts.append((header, known))
        current = [x["text"] for x in grid.rows[header[-1]].values()]
        floor = header[-1]
    segments_: list[tuple[list[int], bool, int, str]] = []  # (表头行, 认出与否, 起始行, 换表迹象)
    for index, (header, known) in enumerate(starts):
        segments_.append((header, known, header[0], ""))
        if not known:
            continue
        end = starts[index + 1][0][0] if index + 1 < len(starts) else 1 << 30
        data_rows = [r for r in sorted(grid.rows) if header[-1] < r < end]
        columns = _columns(grid, header, data_rows)
        _blocks(grid, columns, data_rows)
        if found := _break_row(grid, columns, data_rows, header[-1]):
            segments_.append(([], False, *found))
    tables, candidates = [], []
    for index, (header, known, top, sign) in enumerate(segments_):
        end = segments_[index + 1][2] if index + 1 < len(segments_) else 1 << 30
        above = header[-1] if header else top - 1
        data_rows = [r for r in sorted(grid.rows) if above < r < end]
        # 只剩合并继承、自身没有单元格的行不产生内容
        columns = _columns(grid, header, data_rows)
        if known:
            blocks = _blocks(grid, columns, data_rows)
        else:  # 表头没认出：不沿用上一张表的列归类和单位
            for column in columns:
                column.update(role="other", unit=None)
            blocks = [columns]
        previous_end = (segments_[index - 1][0] or [segments_[index - 1][2]])[-1] if index else 0
        table = dict(id=f"T{first_id + index}", sheet=sheet, header_rows=header, columns=columns,
                     context_rows=[r for r in grid.rows if previous_end < r < top] if not index else [],
                     data_rows=len(data_rows), rows=0, blank_rows=[], total_rows=[], section_rows=[],
                     footer_rows=[], skipped=[], suspect_rows=[])
        if sign:
            table.update(unrecognised=True, break_row=top,
                         note=f"第 {top} 行起疑似换了另一张表（{sign}）：不再沿用上面的列归类和单位")
        elif not known:
            table.update(unrecognised=True, note="疑似表头但未认出：列归类和单位一律留空")
        elif len(blocks) > 1:
            table["note"] = f"并排 {len(blocks)} 张表，按列分块读取，各块分别要有工序引用"
        head = [x["text"] for x in grid.rows.get(header[-1], {}).values()] if header else []
        first_col = columns[0]["col"] if columns else 0
        last = max((r for r in grid.rows if r < top), default=top - 1) if sign else header[-1]
        parents: dict[tuple[int, int], int] = {}
        for r in data_rows:
            table["blank_rows"].extend(range(last + 1, r))
            last = r
            row = grid.rows[r]
            texts = [x["text"] for x in row.values()]

            def skip(reason: str, kind: str | None = None) -> None:
                if kind:
                    table[kind].append(r)
                table["skipped"].append(dict(row=r, reason=reason, text=_brief(texts)))

            if texts == head:
                skip("重复表头")
                continue
            seqs = [grid.at(r, x["col"])[0] for x in columns if x["role"] == "seq"]
            numbered = any(x and re.search(r"\d", x["text"]) for x in seqs)
            total = any(_TOTAL.match(_squash(t)) for t in texts[:2])
            if total and not numbered:
                skip("合计行", "total_rows")
                continue
            if not numbered and _is_footer(texts):
                skip("签字栏", "footer_rows")
                continue
            if len(row) == 1:
                (c, cell), = row.items()
                box = grid.merged.get((r, c))
                text = _squash(cell["text"])
                # 只有整行标题样式（从首列起）才算分节；中间列的合并文字多半是续行
                at_first = c == first_col and not _CODE.match(text)
                wide = box is not None and box[3] - box[1] >= 2 and len(text) <= 20
                in_seq = any(x["col"] == c and x["role"] == "seq" for x in columns) and not re.search(r"\d", text)
                before_header = end - r <= 2 and end < 1 << 30
                if _SECTION.match(text) or (at_first and (wide or _NOTE.match(text) or (in_seq and before_header))):
                    skip("备注行" if _NOTE.match(text) else "分节标题", "section_rows")
                    continue
            found = False
            for number, block in enumerate(blocks):
                entries, direct_key, inherited_key, direct = [], False, None, False
                for column in block:
                    c = column["col"]
                    cell, source, merged = grid.at(r, c)
                    if merged and source[1] != c:
                        continue  # 横向合并的内容只归最左列
                    if not cell or not cell["text"]:
                        continue
                    entry = dict(cell=f"{column_name(source[1])}{source[0]}", role=column["role"],
                                 header=column["header"], text=cell["text"])
                    if merged:
                        entry["merged"] = True
                        if column["role"] in _KEYS:
                            inherited_key = source[0]
                    else:
                        direct = True
                        direct_key = direct_key or column["role"] in _KEYS
                    if cell.get("bad"):
                        entry["problem"] = cell["bad"]
                    entries.append(entry)
                if not direct:
                    continue
                found = True
                item = dict(table=table["id"], sheet=sheet, row=r, cells=entries)
                if len(blocks) > 1:
                    item.update(block=number + 1, columns=[block[0]["col"], block[-1]["col"]])
                if not direct_key:
                    if inherited_key is not None and (inherited_key, number) in parents:
                        item["continuation_of"] = parents[inherited_key, number]
                    else:
                        item["no_key"] = True
                parents[r, number] = item.get("continuation_of", r)
                own = [x for x in entries if not x.get("merged")]
                suspect = None
                if not known:
                    suspect = "所在表的表头没认出"
                elif "continuation_of" not in item:
                    if total:
                        suspect = "像合计行但有工序号"
                    elif item.get("no_key"):
                        suspect = "没有工序号、名称和内容"
                    elif any(x["role"] == "seq" for x in block) and not any(
                            x["role"] == "seq" and re.search(r"\d", x["text"]) for x in entries):
                        suspect = "没有工序号"
                    elif len(own) == 1 and inherited_key is None:
                        suspect = "整行只有一格"
                if suspect:
                    item["suspect"] = suspect
                    table["suspect_rows"].append(r)
                if r in hidden_rows:
                    item["hidden_row"] = True
                cols = [x["col"] for x in block]
                hidden = [column_name(c) for c in cols if any(a <= c <= b for a, b in hidden_cols) and c in row]
                if hidden:
                    item["hidden_cols"] = hidden
                if struck := [f"{column_name(c)}{r}" for c, x in row.items() if x.get("struck") and c in cols]:
                    item["struck"] = struck
                candidates.append(item)
            if found:
                table["rows"] += 1
            else:
                skip("只有合并继承的内容")
        table["suspect_rows"] = sorted(set(table["suspect_rows"]))
        tables.append(table)
    return tables, candidates


def _transposed(grid: _Grid, headers: set[int], found: bool) -> bool:
    """表头词竖排在首列（工序横着排）。"""
    if not grid.rows:
        return False
    first = min(c for row in grid.rows.values() for c in row)
    hits = sum(1 for r, row in grid.rows.items()
               if r not in headers and len(row) >= 2 and first in row and _header_word(row[first]["text"]))
    return hits >= (3 if found else 2)


def _ranges(numbers) -> str:
    out: list[list[int]] = []
    for n in sorted(set(numbers)):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def _capped(items: list, limit: int = 20) -> list:
    return items if len(items) <= limit else items[:limit] + [f"…另有 {len(items) - limit} 项"]


def read(path: Path) -> tuple[str, str, dict, dict]:
    """(read_status, reason, facts, anchors)。损坏、加密、超限一律 unread 并给原因。"""
    if path.stat().st_size > MAX_FILE:
        return "unread", "工作簿超过读取上限", {}, {}
    data = path.read_bytes()
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        from .workbook_xls import load
    else:
        load = _load
    try:
        return _read(load(data))
    except (BadZipFile, KeyError, IndexError, TypeError, ValueError, OverflowError, RuntimeError,
            NotImplementedError, EOFError, zlib.error, ET.ParseError) as exc:
        return "unread", f"无法读取工作簿（损坏、加密或超限）：{exc}", {}, {}


def _read(book: dict[str, Any]) -> tuple[str, str, dict, dict]:
    anchors: dict[str, str] = {}
    values: dict[str, list] = {}
    problems: dict[str, str] = {}
    cell_text: dict[str, str] = {}
    sheets, tables, candidates, reasons = [], [], [], list(book["notes"])
    partial = bool(reasons)
    cut = look = False
    for sheet in book["sheets"]:
        name = sheet["name"]
        state = {} if sheet["state"] == "visible" else {"hidden": True}
        if "skipped" in sheet:
            sheets.append(dict(name=name, **state, unread=[sheet["skipped"]]))
            reasons.append(f"工作表 {name}：{sheet['skipped']}")
            partial = True
            continue
        grid = _Grid(sheet)
        found, rows = _tables(grid, name, sheet["hidden_rows"], sheet["hidden_cols"], len(tables) + 1)
        if state:
            for row in rows:
                row["hidden_sheet"] = True
        tables += found
        candidates += rows
        columns: dict[tuple[int, int], dict] = {}
        keys: dict[int, str] = {}
        for row in rows:
            label = " ".join(x["text"] for x in row["cells"] if x["role"] in ("seq", "name"))
            keys[row["row"]] = f"{keys.get(row['row'], '')} {label}".strip()[:40]
        for table in found:
            ends = [*(r["row"] for r in rows if r["table"] == table["id"]), *(x["row"] for x in table["skipped"])]
            for column in table["columns"]:
                for r in ends:
                    columns[r, column["col"]] = column
        bad: dict[str, list[str]] = {}
        for (r, c), cell in sorted(sheet["cells"].items()):
            ref = f"{column_name(c)}{r}"
            key = f"{name}!{ref}"
            if not cell["text"]:
                continue
            if len(anchors) >= MAX_ANCHORS:
                cut = True
                break
            column = columns.get((r, c))
            text = f"{column['header']}：{cell['text']}" if column else cell["text"]
            notes = [f"行 {r}" + (f" {keys[r]}" if keys.get(r) else "")] if column else []
            if (r, c) in sheet["comments"]:
                notes.append("批注：" + sheet["comments"][r, c])
            if cell.get("struck"):
                notes.append("删除线")
            if r in sheet["hidden_rows"] or any(a <= c <= b for a, b in sheet["hidden_cols"]) or state:
                notes.append("隐藏")
            anchors[key] = text + (f"〔{'；'.join(notes)}〕" if notes else "")
            cell_text[key] = cell["text"]
            if cell.get("bad"):
                bad.setdefault(cell["bad"], []).append(ref)
                problems[key] = cell["bad"]
            elif not (column and column["role"] in ("seq", "step_no", "prior")):
                unit = column["unit"] if column else None
                parsed = parse_value(cell["text"], unit)
                if parsed:
                    if "number" in cell:
                        for item in parsed:
                            if "nominal" in item and item["nominal"] != cell["number"] and item.get("unit") != "%":
                                item["stored"] = cell["number"]
                    values[key] = parsed
        for (r, c), note in sheet["comments"].items():
            key = f"{name}!{column_name(c)}{r}"
            if key not in anchors and len(anchors) < MAX_ANCHORS:
                anchors[key] = f"〔空单元格；批注：{note}〕"
        info = dict(name=name, **state, cells=len(sheet["cells"]), tables=[t["id"] for t in found])
        if sheet["hidden_rows"]:
            info["hidden_rows"] = _ranges(sheet["hidden_rows"])
        if sheet["hidden_cols"]:
            info["hidden_cols"] = [f"{column_name(a)}:{column_name(min(b, 16384))}" for a, b in sheet["hidden_cols"]]
        if sheet["merges"]:
            info["merged_ranges"] = len(sheet["merges"])
        if sheet["comments"]:
            info["comments"] = len(sheet["comments"])
        if sheet["unread"]:
            info["unread"] = sheet["unread"]
            reasons.append(f"工作表 {name}：有{'、'.join(sheet['unread'])}，内容未读取")
            partial = look = True
        for label, key in (("公式无缓存值", "formula_without_cache"), ("错误值", "errors")):
            if label in bad:
                info[key] = _capped(bad[label])
                reasons.append(f"工作表 {name}：{len(bad[label])} 处{label}（{'、'.join(map(str, _capped(bad[label], 8)))}）")
                partial = partial or label == "公式无缓存值"
        if sheet["merges_skipped"]:
            reasons.append(f"工作表 {name}：{sheet['merges_skipped']} 个超限合并区域未处理")
            partial = True
        if sheet["truncated"] or any(x.get("cut") for x in sheet["cells"].values()):
            reasons.append(f"工作表 {name}：超出单元格数或单格文字上限，部分内容未读取")
            partial = True
        for table in found:
            where = f"工作表 {name} {table['id']}"
            if sign := table.get("break_row"):
                reasons.append(f"{where}：{table['note']}，第 {sign} 行及以下的单位和含义请对原表核对")
                partial = True
            elif table.get("unrecognised"):
                reasons.append(f"{where}：第 {table['header_rows'][0]} 行疑似另一张表的表头但没认出，该表列归类和单位已清空")
                partial = True
            if len({x.get("block") for x in rows if x["table"] == table["id"]}) > 1:
                reasons.append(f"{where}：{table['note']}")
                partial = True
            if table["suspect_rows"]:
                texts = "；".join(f"{r}「{_brief([x['text'] for x in grid.rows[r].values()])}」"
                                 for r in table["suspect_rows"][:8])
                reasons.append(f"{where}：第 {_ranges(table['suspect_rows'])} 行拿不准是不是工序（已按疑似工序行保留）：{texts}")
                partial = True
            if table["data_rows"] != table["rows"] + len(table["skipped"]):
                reasons.append(f"{where}：数据区 {table['data_rows']} 行，候选 {table['rows']} 行加跳过 "
                               f"{len(table['skipped'])} 行，对不上")
                partial = True
        headers = {r for t in found for r in t["header_rows"]}
        if _transposed(grid, headers, bool(found)):
            reasons.append(f"工作表 {name}：疑似工序横向排列（转置表），没有按工序读取，须人工阅读原表")
            partial = True
        skipped_rows = {x["row"] for t in found for x in t["skipped"]}
        start = min((t["header_rows"][-1] for t in found if t["header_rows"]), default=0)
        colours = {sheet["fills"].get(place) for place in sheet["cells"].keys() | sheet["fills"].keys()
                   if place[0] > start and place[0] not in headers | skipped_rows}
        if len(colours) > 1 or (sheet["conditional"] and sheet["cells"]):
            what = "条件格式" if len(colours) <= 1 else "不同的填充色"
            reasons.append(f"工作表 {name}：数据区有{what}，颜色未读取，可能有含义")
            partial = True
        if sheet["cells"] and not found:
            reasons.append(f"工作表 {name}：没有认出工序表头，只给单元格锚点，漏工序检查不覆盖本表")
            partial = True
        if found:
            info["skipped_rows"] = sum(len(t["skipped"]) for t in found)
        sheets.append(info)
    if cut:
        reasons.append(f"单元格超过 {MAX_ANCHORS} 个，之后的没有锚点")
        partial = True
    if look:
        reasons.insert(0, LOOK)
    if book["external"]:
        reasons.append("含外部链接，只读了本文件内的缓存值")
    for row in candidates:
        for entry in row["cells"]:
            if entry["role"] not in ("seq", "step_no", "prior"):
                if parsed := values.get(f"{row['sheet']}!{entry['cell']}"):
                    entry["values"] = parsed
    seen: dict[str, list[str]] = {}
    sequence = []
    for row in candidates:
        seq = next((x for x in row["cells"] if x["role"] == "seq"), None)
        prior = next((x for x in row["cells"] if x["role"] == "prior"), None)
        if seq and not seq.get("merged"):
            seen.setdefault(seq["text"], []).append(f"{row['sheet']}!{seq['cell']}")
        if prior or (seq and not seq.get("merged")):
            item = {"at": f"{row['sheet']}!{(seq or prior)['cell']}"}
            if seq:
                item["seq"] = seq["text"]
            if prior:
                item["after"] = [x for x in re.split(r"[,，、;；+\s]+", prior["text"]) if x]
                item["after_text"] = prior["text"]
            sequence.append(item)
    duplicates = [{"seq": k, "at": v} for k, v in seen.items() if len(v) > 1]
    if not anchors:
        return "unread", "；".join(reasons) or "工作簿没有可读的单元格", {}, {}
    facts = dict(workbook=True, date_system=1904 if book["date1904"] else 1900, sheets=sheets, tables=tables,
                 candidates=candidates, sequence=sequence, duplicate_seq=duplicates, cell_values=values,
                 cell_problems=problems, cell_text=cell_text, order_note=ORDER_NOTE)
    return "partial" if partial else "read", "；".join(map(str, _capped(reasons, 30))), facts, anchors


# ---------------- 返回裁剪 ----------------
def is_workbook(row: dict[str, Any]) -> bool:
    return bool(row["facts"].get("workbook"))


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def segments(row: dict[str, Any]) -> list[dict[str, Any]]:
    """按工作表和行号顺序切段：候选行给结构，其余单元格给锚点原文。"""
    candidates: dict[tuple[str, int], list] = {}
    for c in row["facts"]["candidates"]:
        candidates.setdefault((c["sheet"], c["row"]), []).append(c)
    covered = {f"{c['sheet']}!{x['cell']}" for c in row["facts"]["candidates"] for x in c["cells"]}
    skipped = {(t["sheet"], x["row"]): x | {"sheet": t["sheet"]}
               for t in row["facts"]["tables"] for x in t.get("skipped", [])}
    lines: dict[tuple[str, int], dict[str, str]] = {}
    for key, text in row["anchors"].items():
        sheet, _, ref = key.rpartition("!")
        line = lines.setdefault((sheet, _position(ref)[0]), {})
        # 候选行已带原文；批注、删除线等附注仍要给出
        if key not in covered or "批注：" in text:
            line[key] = text
    order = {s["name"]: i for i, s in enumerate(row["facts"]["sheets"])}
    out: list[dict[str, Any]] = []
    used = SEGMENT_CHARS
    for place in sorted(lines.keys() | candidates.keys() | skipped.keys(), key=lambda p: (order[p[0]], p[1])):
        items, other, gone = candidates.get(place, []), lines.get(place, {}), skipped.get(place)
        size = sum(map(_size, items)) + (_size(other) if other else 0) + (_size(gone) if gone else 0)
        if not size:
            continue
        if used + size > SEGMENT_CHARS:
            out.append({"candidates": [], "other_anchors": {}})
            used = 0
        used += size
        out[-1]["candidates"].extend(items)
        if gone:
            out[-1].setdefault("skipped_rows", []).append(gone)
        out[-1]["other_anchors"].update(other)
    return out


def summary(row: dict[str, Any]) -> dict[str, Any]:
    """受控大小的表结构摘要；明细用 part='inputs/<文件号>/<段号>'。"""
    facts = row["facts"]
    tables = []
    for t in facts["tables"][:30]:
        columns = [f"{column_name(c['col'])} {c['header'][:30]} → {c['role']}" + (f" [{c['unit']}]" if c["unit"] else "")
                   for c in t["columns"][:40]]
        item = dict(id=t["id"], sheet=t["sheet"], header_rows=t["header_rows"], columns=columns,
                    candidate_rows=_ranges(c["row"] for c in facts["candidates"] if c["table"] == t["id"]))
        for key in ("context_rows", "blank_rows", "total_rows", "section_rows", "footer_rows"):
            if t[key]:
                item[key] = _ranges(t[key])
        if "note" in t:
            item["note"] = t["note"]
        item["reconcile"] = f"数据区 {t['data_rows']} 行 = 候选 {t['rows']} 行 + 跳过 {len(t['skipped'])} 行"
        if t["skipped"]:
            item["skipped"] = _capped([f"{x['row']} {x['reason']}：{x['text']}" for x in t["skipped"]], 8)
        if t["suspect_rows"]:
            item["suspect_rows"] = _ranges(t["suspect_rows"])
        tables.append(item)
    parts = len(segments(row))
    return dict(workbook=True, date_system=facts["date_system"], sheets=facts["sheets"], tables=tables,
                table_count=len(facts["tables"]), candidate_count=len(facts["candidates"]),
                duplicate_seq=_capped(facts["duplicate_seq"]), sequence=_capped(facts["sequence"], 40),
                sequence_count=len(facts["sequence"]), order_note=ORDER_NOTE, segments=parts,
                detail=f"cad_project_get(project, part='inputs/{row['id']}/1')，共 {parts} 段")
