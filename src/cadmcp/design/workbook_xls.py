"""用 xlrd 读旧版 .xls，给出与 workbook._load 相同的结构。

xlrd 不给图片、图表和宏的信息，这些另按记录流扫一遍，只取个数和左上角单元格。"""
from __future__ import annotations

import io
import struct
from typing import Any

from . import workbook as wb

MAX_RECORD_CELLS = 10 * wb.MAX_CELLS  # xlrd 会把全部单元格（含只有格式的空格）装进内存，先数再读
_OBJECTS = {0x08: "图片", 0x05: "图表或图示", **dict.fromkeys((0, 1, 2, 3, 4, 6, 9, 0x1E), "形状/文本框"),
            **dict.fromkeys((7, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13), "控件")}  # 不含批注框和筛选箭头
_SHEET_KINDS = {1: "宏", 2: "图表", 6: "VBA 模块"}
_CELLS = {0x06, 0x201, 0x203, 0x204, 0x205, 0x27E, 0xFD, 0xD6}


def _corner(data: bytes, last: str | None) -> str | None:
    """绘图记录里最后一个对象的左上角单元格；组合内的子对象沿用组合的位置。"""
    pos, out = 0, None
    while pos + 8 <= len(data):
        head, kind, size = struct.unpack_from("<HHI", data, pos)
        if kind == 0xF010 and pos + 18 <= len(data):
            col, _, row = struct.unpack_from("<HHH", data, pos + 10)
            out = f"{wb.column_name(col + 1)}{row + 1}"
        elif kind == 0xF00F:
            out = last
        pos += 8 if head & 0xF == 0xF else 8 + size
    return out


def _scan(stream: bytes) -> dict[str, Any]:
    """BIFF8 记录流：全部工作表的名称、状态和类型，各表的对象、条件格式和公式。"""
    sheets: list[dict[str, Any]] = []
    starts: dict[int, dict[str, Any]] = {}
    external, pos, depth, cells = False, 0, 0, 0
    now: dict[str, Any] | None = None
    place: str | None = None
    while pos + 4 <= len(stream):
        code, size = struct.unpack_from("<HH", stream, pos)
        data = stream[pos + 4:pos + 4 + size]
        if code == 0x809:
            depth += 1
            if depth == 1:
                now, place = starts.get(pos), None
        elif code == 0x0A:
            depth -= 1
        elif depth == 1 and code == 0x85 and size >= 8:
            offset, state, kind, length, wide = struct.unpack_from("<IBBBB", data)
            name = data[8:8 + length * 2].decode("utf-16-le") if wide & 1 else data[8:8 + length].decode("latin-1")
            sheet = dict(name=name, state=("visible", "hidden", "veryHidden")[min(state & 3, 2)], kind=kind,
                         objects=[], other=[], conditional=False, formulas={})
            sheets.append(sheet)
            starts[offset] = sheet
        elif depth == 1 and code == 0x1AE:
            external = external or not (size == 4 and data[2:4] in (b"\x01\x04", b"\x01\x3a"))
        elif depth == 1 and now is not None:
            if code in _CELLS:
                cells += 1
            elif code in (0xBD, 0xBE):
                cells += (size - 6) // (6 if code == 0xBD else 2)
            if code == 0x06 and size >= 14:
                row, col = struct.unpack_from("<HH", data)
                now["formulas"][row, col] = data[6:14]
            elif code == 0xEC:
                place = _corner(data, place)
            elif code == 0x5D and size >= 6:
                if label := _OBJECTS.get(struct.unpack_from("<H", data, 4)[0]):
                    now["objects"].append((label, place))
            elif code == 0xE9:
                now["other"].append("背景图片")
            elif code == 0x866:
                now["other"].append("页眉页脚图片")
            elif code in (0x1B0, 0x87A):
                now["conditional"] = True
        if cells > MAX_RECORD_CELLS:
            raise wb.Unreadable("单元格记录过多")
        pos += 4 + size
    # 有的写出程序不算公式，全部记成“空文本”；只要有一个公式带结果，空文本就当真
    results = [v for s in sheets for v in s["formulas"].values()]
    blank = [v for v in results if v[0] == 3 and v[6:] == b"\xff\xff"]
    return dict(sheets=sheets, external=external, uncalculated=bool(results) and len(blank) == len(results))


def _sheet(book: Any, sheet: Any, extra: dict[str, Any], uncalculated: bool, budget: int) -> dict[str, Any]:
    import xlrd

    cells, fills, truncated = {}, {}, False
    for r in range(sheet.nrows):
        for c in range(sheet.row_len(r)):
            kind, value = sheet.cell_type(r, c), sheet.cell_value(r, c)
            xf = book.xf_list[sheet.cell_xf_index(r, c)]
            back = xf.background
            if (back.fill_pattern and len(fills) < wb.MAX_CELLS
                    and book.colour_map.get(back.pattern_colour_index) not in (None, (255, 255, 255))):
                fills[r + 1, c + 1] = f"{back.fill_pattern}/{back.pattern_colour_index}"
            out: dict[str, Any] = {}
            if uncalculated and (r, c) in extra["formulas"]:
                out.update(text="〔公式无缓存值，未计算〕", bad="公式无缓存值")
            elif kind == xlrd.XL_CELL_TEXT:
                out["text"] = value.strip()
            elif kind in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
                ident = xf.format_key
                code = book.format_map[ident].format_str if ident in book.format_map else "General"
                out.update(wb._number(value, *wb._format(ident, wb._BUILTIN.get(ident, code), False), bool(book.datemode)))
                out["text"] = out["text"].strip()
            elif kind == xlrd.XL_CELL_BOOLEAN:
                out["text"] = "TRUE" if value else "FALSE"
            elif kind == xlrd.XL_CELL_ERROR:
                out.update(text=xlrd.error_text_from_code.get(value, f"错误 {value}"), bad="错误值")
            if not out.get("text"):
                continue
            if len(cells) >= budget:
                truncated = True
                break
            if len(out["text"]) > wb.MAX_TEXT:
                out.update(text=out["text"][:wb.MAX_TEXT] + "…", cut=True)
            if (r, c) in extra["formulas"]:
                out["formula"] = True
            fonts = [xf.font_index, *(font for _, font in sheet.rich_text_runlist_map.get((r, c), ()))]
            if any(book.font_list[i].struck_out for i in fonts if i < len(book.font_list)):
                out["struck"] = True
            cells[r + 1, c + 1] = out
        if truncated:
            break
    merges, skipped = wb._merge((r1 + 1, c1 + 1, r2, c2) for r1, r2, c1, c2 in sheet.merged_cells)
    return dict(cells=cells, fills=fills, conditional=extra["conditional"],
                hidden_rows={r + 1 for r, info in sheet.rowinfo_map.items() if info.hidden},
                hidden_cols=[(c + 1, c + 1) for c, info in sorted(sheet.colinfo_map.items()) if info.hidden],
                merges=merges, merges_skipped=skipped,
                comments={(r + 1, c + 1): note.text.strip()[:wb.MAX_TEXT] for (r, c), note in sheet.cell_note_map.items()
                          if note.text.strip()},
                unread=wb._spots(extra["objects"]) + list(dict.fromkeys(extra["other"])), truncated=truncated)


def load(data: bytes) -> dict[str, Any]:
    """OLE 复合文件里的工作簿。读不了一律抛 Unreadable 并说明原因。"""
    if "EncryptedPackage".encode("utf-16-le") in data:
        raise wb.Unreadable("文件已加密，请去掉密码后另存")
    try:
        import xlrd
        from xlrd.compdoc import CompDoc
    except ImportError:
        raise wb.Unreadable("缺少 xlrd，读不了旧版 .xls；安装后重新读取，或另存为 xlsx") from None
    log = io.StringIO()  # xlrd 默认往标准输出写提示，会弄坏 stdio 服务的消息流
    try:
        mem, start, size = CompDoc(data, log).locate_named_stream("Workbook")
        scan = _scan(bytes(mem[start:start + size])) if mem else None
        book = xlrd.open_workbook(file_contents=data, logfile=log, formatting_info=True, ragged_rows=True)
    except wb.Unreadable:
        raise
    except Exception as exc:  # 损坏的文件会让 xlrd 抛出各种异常（struct.error、AssertionError 等）
        if "encrypted" in str(exc):
            raise wb.Unreadable("文件已加密，请去掉密码后另存") from None
        raise wb.Unreadable(f"旧版 .xls 已损坏或不是 Excel 工作簿：{exc or type(exc).__name__}") from None
    notes = []
    if scan is None or book.biff_version < 80:
        notes.append("Excel 97 以前的格式，合并单元格、批注、图片和图表没有检查")
        scan = dict(external=False, uncalculated=False, sheets=[
            dict(name=s.name, state=("visible", "hidden", "veryHidden")[min(s.visibility, 2)], kind=0,
                 objects=[], other=[], conditional=False, formulas={}) for s in book.sheets()])
    if "_VBA_PROJECT_CUR".encode("utf-16-le") in data:
        notes.append("含宏，未执行、未读取")
    if not 1 <= len(scan["sheets"]) <= wb.MAX_SHEETS:
        raise wb.Unreadable(f"工作表数须为 1 到 {wb.MAX_SHEETS}，实际 {len(scan['sheets'])}")
    sheets, total = [], 0
    for extra in scan["sheets"]:
        base = dict(name=extra["name"], state=extra["state"])
        if extra["kind"]:
            sheets.append(base | dict(skipped=f"{_SHEET_KINDS.get(extra['kind'], '未知')} 类型工作表未读取"))
            continue
        try:
            sheet = _sheet(book, book.sheet_by_name(extra["name"]), extra, scan["uncalculated"], wb.MAX_CELLS - total)
        except (xlrd.XLRDError, struct.error, AttributeError) as exc:
            raise wb.Unreadable(f"工作表 {extra['name']} 已损坏：{exc}") from None
        total += len(sheet["cells"])
        sheets.append(base | sheet)
    return dict(sheets=sheets, date1904=bool(book.datemode), notes=notes, external=scan["external"])
