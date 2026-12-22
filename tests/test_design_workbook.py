"""Excel 工艺表读取、分段返回、单元格核对和端到端主流程。样表全部在测试里用标准库生成。"""
import json
import random
import sys
import zipfile
from xml.sax.saxutils import escape, quoteattr

import pytest

import design_flow as flow  # noqa: E402
import xls_writer as xls  # noqa: E402

from cadmcp.design import check, inputs, layout, model, workbook  # noqa: E402
from cadmcp.gateway import server  # noqa: E402
from cadmcp.gateway.service import CadService  # noqa: E402
from cadmcp.registry import catalog, modules  # noqa: E402

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"

# 样式号：0 常规，1 日期，2 日期时间，3 带单位的自定义格式，4 删除线，5 百分比，6 一位小数
STYLES = f"""<styleSheet xmlns="{MAIN}">
<numFmts count="2"><numFmt numFmtId="164" formatCode="0&quot;s&quot;"/>
<numFmt numFmtId="165" formatCode="yyyy&quot;年&quot;m&quot;月&quot;d&quot;日&quot;\\ h:mm"/></numFmts>
<fonts count="2"><font/><font><strike/></font></fonts>
<cellXfs count="7"><xf numFmtId="0" fontId="0"/><xf numFmtId="14" fontId="0"/><xf numFmtId="165" fontId="0"/>
<xf numFmtId="164" fontId="0"/><xf numFmtId="0" fontId="1"/><xf numFmtId="10" fontId="0"/>
<xf numFmtId="2" fontId="0"/></cellXfs></styleSheet>"""


def rels(rows):
    body = "".join(f'<Relationship Id="{i}" Type="{REL}/{kind}" Target={quoteattr(target)}/>'
                   for i, kind, target in rows)
    return f'<Relationships xmlns="{PKG}">{body}</Relationships>'


def cell_xml(ref, value):
    """值：str=内联字符串，数字，bool，("s",n)，("f",公式,缓存或None)，("e",错误)，("style",号,值)。"""
    style = ""
    if isinstance(value, tuple) and value[0] == "style":
        style, value = f' s="{value[1]}"', value[2]
    head = f'<c r="{ref}"{style}'
    if isinstance(value, tuple):
        if value[0] == "s":
            return f'{head} t="s"><v>{value[1]}</v></c>'
        if value[0] == "e":
            return f'{head} t="e"><v>{value[1]}</v></c>'
        cached = "" if value[2] is None else f"<v>{value[2]}</v>"
        return f"{head}><f>{escape(value[1])}</f>{cached}</c>"
    if isinstance(value, bool):
        return f'{head} t="b"><v>{int(value)}</v></c>'
    if isinstance(value, (int, float)):
        return f"{head}><v>{value}</v></c>"
    if value is None:
        return f"{head}/>"
    return f'{head} t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>'


def sheet_xml(cells, merges=(), hidden_rows=(), hidden_cols=(), extra=""):
    rows = {}
    for ref, value in cells.items():
        r, c = workbook._position(ref)
        rows.setdefault(r, []).append((c, cell_xml(ref, value)))
    data = "".join(f'<row r="{r}"{" hidden=" + chr(34) + "1" + chr(34) if r in hidden_rows else ""}>'
                   + "".join(x for _, x in sorted(rows[r])) + "</row>" for r in sorted(rows))
    cols = "".join(f'<col min="{c}" max="{c}" hidden="1"/>' for c in hidden_cols)
    merged = "".join(f'<mergeCell ref="{m}"/>' for m in merges)
    return (f'<worksheet xmlns="{MAIN}" xmlns:r="{REL}">' + (f"<cols>{cols}</cols>" if cols else "")
            + f"<sheetData>{data}</sheetData>" + (f"<mergeCells>{merged}</mergeCells>" if merged else "")
            + extra + "</worksheet>")


def make_xlsx(path, sheets, *, shared="", date1904=False, parts=None, sheet_rels=None):
    """sheets: [(名称, 状态, 工作表 XML)]。"""
    listing = "".join(f'<sheet name={quoteattr(name)} sheetId="{i}" r:id="rId{i}"'
                      + (f' state="{state}"' if state else "") + "/>"
                      for i, (name, state, _) in enumerate(sheets, 1))
    book_rels = [(f"rId{i}", "worksheet", f"worksheets/sheet{i}.xml") for i in range(1, len(sheets) + 1)]
    book_rels += [("rIdS", "styles", "styles.xml"), ("rIdT", "sharedStrings", "/xl/sharedStrings.xml")]
    files = {
        "_rels/.rels": rels([("rId1", "officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": f'<workbook xmlns="{MAIN}" xmlns:r="{REL}">'
                           f'<workbookPr{" date1904=" + chr(34) + "1" + chr(34) if date1904 else ""}/>'
                           f"<sheets>{listing}</sheets></workbook>",
        "xl/_rels/workbook.xml.rels": rels(book_rels),
        "xl/styles.xml": STYLES,
        "xl/sharedStrings.xml": f'<sst xmlns="{MAIN}">{shared}</sst>',
    }
    for i, (_, _, xml) in enumerate(sheets, 1):
        files[f"xl/worksheets/sheet{i}.xml"] = xml
    for i, rows in (sheet_rels or {}).items():
        files[f"xl/worksheets/_rels/sheet{i}.xml.rels"] = rels(rows)
    files.update(parts or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


SHEET = "总装 工序(A)!#1"


def process_sheet():
    """标题 + 项目信息 + 两行合并表头 + 合并工序号 + 隐藏行 + 合计 + 签字栏。"""
    cells = {
        "A1": "装配工艺表", "A2": "整线节拍：≤45s",
        "A4": "工序号", "B4": "工序名称", "C4": "作业内容", "D4": "工艺参数", "F4": "节拍(s)", "G4": "人数",
        "H4": "前置工序", "I4": "色标代码", "J4": "检验要求",
        "D5": "扭矩(N·m)", "E5": "压力",
        "A6": 10, "B6": ("s", 0), "C6": "放入底座", "E6": "0.5MPa", "F6": 12, "G6": 1, "I6": "红",
        "A7": 20, "B7": "锁螺丝", "C7": "拧紧两颗螺钉", "D7": "8±0.5N·m", "F7": ("style", 3, 30), "H7": "10",
        "C8": "复拧确认", "D8": 8, "J8": "扭矩抽检",
        "D9": "按样件",
        "A10": 30, "B10": "压装衬套", "C10": "压入衬套", "D10": ("f", "D7*1", None), "E10": "≥0.4 MPa",
        "F10": ("f", "F6+3", 15), "H10": "10、20",
        "A12": 30, "B12": "贴标", "C12": ("style", 4, "贴旧标签"), "F12": "约5秒", "I12": ("e", "#REF!"),
        "A13": "合计", "F13": ("f", "SUM(F6:F12)", 62),
        "A14": "编制：张三",
    }
    merges = ["A1:J1", "A4:A5", "B4:B5", "C4:C5", "D4:E4", "F4:F5", "G4:G5", "H4:H5", "I4:I5", "J4:J5",
              "A7:A9", "B7:B9"]
    return sheet_xml(cells, merges, hidden_rows=(10,), extra="")


def second_sheet():
    return sheet_xml({"A1": "序号", "B1": "动作", "C1": "设备", "D1": "备注",
                      "A2": 1, "B2": "上料", "C2": "振动盘",
                      "A5": "表二：返修", "A6": "序号", "B6": "动作", "C6": "设备", "D6": "备注",
                      "A7": 1, "B7": "返修拆解", "C7": "气批"}, hidden_cols=(3,))


def sample(path, **kwargs):
    comments = (f'<comments xmlns="{MAIN}"><commentList><comment ref="D7"><text><r><t>扭矩由客户确认</t></r></text>'
                "</comment></commentList></comments>")
    drawing = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing">'
               "<xdr:twoCellAnchor><xdr:from><xdr:col>1</xdr:col><xdr:row>2</xdr:row></xdr:from><xdr:pic/></xdr:twoCellAnchor>"
               "<xdr:twoCellAnchor><xdr:sp/></xdr:twoCellAnchor>"
               "<xdr:twoCellAnchor><xdr:graphicFrame/></xdr:twoCellAnchor></xdr:wsDr>")
    return make_xlsx(
        path, [(SHEET, "", process_sheet()), ("返修", "", second_sheet()),
               ("旧版", "hidden", sheet_xml({"A1": "工序号", "B1": "工序名称", "A2": 5, "B2": "清洗"}))],
        shared="<si><r><t>上</t></r><r><t>料</t></r><rPh><t>shangliao</t></rPh></si>",
        sheet_rels={1: [("rId1", "comments", "../comments1.xml"), ("rId2", "drawing", "../drawings/drawing1.xml")]},
        parts={"xl/comments1.xml": comments, "xl/drawings/drawing1.xml": drawing,
               "xl/vbaProject.bin": "x"}, **kwargs)


def read(path):
    return dict(zip(("status", "reason", "facts", "anchors"), workbook.read(path)))


def row_of(facts, row, sheet=SHEET):
    return next(c for c in facts["candidates"] if c["sheet"] == sheet and c["row"] == row)


def entry(item, cell):
    return next(x for x in item["cells"] if x["cell"] == cell)


def test_reads_cells_and_reports_what_is_unread(tmp_path):
    out = read(sample(tmp_path / "p.xlsm"))
    anchors, facts = out["anchors"], out["facts"]
    assert out["status"] == "partial"
    for text in ("含宏", "1 个图片", "1 个形状", "1 个图表", "公式无缓存值", "错误值"):
        assert text in out["reason"]
    assert anchors[f"{SHEET}!B6"].startswith("工序名称：上料")  # 共享富文本，忽略拼音
    assert anchors[f"{SHEET}!F7"].startswith("节拍(s)：30s") and "行 7 20 锁螺丝" in anchors[f"{SHEET}!F7"]
    assert "批注：扭矩由客户确认" in anchors[f"{SHEET}!D7"]
    assert "公式无缓存值" in anchors[f"{SHEET}!D10"] and f"{SHEET}!D10" not in facts["cell_values"]
    assert anchors[f"{SHEET}!F10"].startswith("节拍(s)：15")  # 公式缓存值
    assert "删除线" in anchors[f"{SHEET}!C12"] and "#REF!" in anchors[f"{SHEET}!I12"]
    assert f"{SHEET}!B8" not in anchors  # 合并区只有左上角有锚点
    sheets = {s["name"]: s for s in facts["sheets"]}
    assert sheets[SHEET]["hidden_rows"] == "10" and sheets[SHEET]["formula_without_cache"] == ["D10"]
    assert sheets[SHEET]["errors"] == ["I12"] and sheets["返修"]["hidden_cols"] == ["C:C"]
    assert sheets["旧版"]["hidden"]


def test_table_structure_and_candidates(tmp_path):
    facts = read(sample(tmp_path / "p.xlsx"))["facts"]
    main = facts["tables"][0]
    assert main["header_rows"] == [4, 5] and main["context_rows"] == [1, 2]
    columns = {workbook.column_name(c["col"]): c for c in main["columns"]}
    assert {k: v["role"] for k, v in columns.items()} == {
        "A": "seq", "B": "name", "C": "action", "D": "param", "E": "param", "F": "takt", "G": "people",
        "H": "prior", "I": "other", "J": "inspection"}
    assert columns["I"]["header"] == "色标代码" and columns["D"]["header"] == "工艺参数/扭矩(N·m)"
    assert columns["D"]["unit"] == "N·m" and columns["E"]["unit"] is None and columns["F"]["unit"] == "s"
    assert main["total_rows"] == [13] and main["footer_rows"] == [14] and main["blank_rows"] == [11]
    assert [c["row"] for c in facts["candidates"] if c["sheet"] == SHEET] == [6, 7, 8, 9, 10, 12]

    sub = row_of(facts, 8)  # 合并继承的工序号和名称，自身有内容，单独成行
    assert entry(sub, "A7")["merged"] and entry(sub, "B7")["merged"] and "continuation_of" not in sub
    assert entry(sub, "D8")["values"] == [{"nominal": 8.0, "unit": "N·m", "unit_source": "表头"}]
    assert row_of(facts, 9)["continuation_of"] == 7
    assert entry(row_of(facts, 7), "D7")["values"][0] == {
        "nominal": 8.0, "min": 7.5, "max": 8.5, "op": "±", "unit": "N·m", "unit_source": "单元格"}
    assert entry(row_of(facts, 10), "E10")["values"][0] == {
        "min": 0.4, "op": "≥", "unit": "MPa", "unit_source": "单元格"}
    assert entry(row_of(facts, 7), "F7")["values"][0]["unit_source"] == "单元格"  # 单位来自数字格式
    assert entry(row_of(facts, 6), "G6")["values"][0] == {"nominal": 1.0, "unit": None, "unit_source": "缺失"}
    assert "values" not in entry(row_of(facts, 9), "D9")
    assert row_of(facts, 10)["hidden_row"] and row_of(facts, 12)["struck"] == ["C12"]

    second = [t for t in facts["tables"] if t["sheet"] == "返修"]
    assert [t["header_rows"] for t in second] == [[1], [6]] and second[0]["section_rows"] == [5]
    assert [c["row"] for c in facts["candidates"] if c["sheet"] == "返修"] == [2, 7]
    assert row_of(facts, 2, "返修")["hidden_cols"] == ["C"]
    assert row_of(facts, 2, "旧版")["hidden_sheet"]
    assert [d["seq"] for d in facts["duplicate_seq"]] == ["30", "1"]
    prior = {s["at"]: s.get("after") for s in facts["sequence"]}
    assert prior[f"{SHEET}!A10"] == ["10", "20"] and prior[f"{SHEET}!A6"] is None
    assert "不代表" in facts["order_note"]


@pytest.mark.parametrize("date1904,day", [(False, "2024-03-01"), (True, "2028-03-02")])
def test_dates_and_number_formats(tmp_path, date1904, day):
    cells = {"A1": ("style", 1, 45352), "B1": ("style", 2, 45352.5), "C1": ("style", 3, 45),
             "D1": ("style", 5, 0.125), "E1": ("style", 6, 8.04), "F1": True, "G1": 3.0}
    anchors = read(make_xlsx(tmp_path / "d.xlsx", [("S", "", sheet_xml(cells))], date1904=date1904))["anchors"]
    assert anchors["S!A1"] == day and anchors["S!B1"] == day + " 12:00:00"
    assert [anchors[f"S!{c}1"] for c in "CDEFG"] == ["45s", "12.50%", "8.04", "TRUE", "3"]


@pytest.mark.parametrize("text,unit,expected", [
    ("≤45s", None, [{"max": 45.0, "op": "≤", "unit": "s", "unit_source": "单元格"}]),
    ("8±0.5N·m", None, [{"nominal": 8.0, "min": 7.5, "max": 8.5, "op": "±", "unit": "N·m", "unit_source": "单元格"}]),
    ("30~45", "s", [{"min": 30.0, "max": 45.0, "op": "范围", "unit": "s", "unit_source": "表头"}]),
    ("45", None, [{"nominal": 45.0, "unit": None, "unit_source": "缺失"}]),
    ("扭矩：8N.m；时间3秒", None, [{"label": "扭矩", "nominal": 8.0, "unit": "N·m", "unit_source": "单元格"},
                             {"label": "时间", "nominal": 3.0, "unit": "s", "unit_source": "单元格"}]),
    ("超过45s", None, [{"min": 45.0, "op": ">", "unit": "s", "unit_source": "单元格"}]),
    ("尽量不超45s", None, None), ("M8螺钉", None, None), ("按样件", "s", None), ("M8", None, None), ("2颗", None, None)])
def test_parse_value(text, unit, expected):
    assert workbook.parse_value(text, unit) == expected


def test_merged_header_and_total_like_rows_are_not_swallowed(tmp_path):
    cells = {"A1": "工序号", "B1": "作业内容", "D1": "设备", "A2": "OP10", "B2": "上料", "C2": "人工", "D2": "料架",
             "A3": "OP20", "B3": "汇总检查", "D3": "台", "A4": "OP30", "B4": "总计数器安装", "A5": "合计：", "B5": "3"}
    facts = read(make_xlsx(tmp_path / "m.xlsx", [("S", "", sheet_xml(cells, merges=["B1:C1"]))]))["facts"]
    assert facts["tables"][0]["header_rows"] == [1] and facts["tables"][0]["total_rows"] == [5]
    assert [c["row"] for c in facts["candidates"]] == [2, 3, 4]


def test_text_format_and_unrecognised_sheet(tmp_path):
    styles = STYLES.replace('<cellXfs count="7">', '<cellXfs count="8">').replace(
        "</cellXfs>", '<xf numFmtId="49" fontId="0"/></cellXfs>')
    out = read(make_xlsx(tmp_path / "t.xlsx", [("S", "", sheet_xml({"A1": ("style", 7, 12)}))],
                         parts={"xl/styles.xml": styles}))
    assert out["anchors"]["S!A1"] == "12" and out["status"] == "partial" and "表头" in out["reason"]


def bomb(path):
    make_xlsx(path, [("S", "", sheet_xml({"A1": "x" * (8 << 20)}))])


def entity(path):
    make_xlsx(path, [("S", "", '<!DOCTYPE a [<!ENTITY x "y">]>' + sheet_xml({"A1": "a"}))])


def utf16(path):
    xml = '<!DOCTYPE a [<!ENTITY x "y">]><a/>'.encode("utf-16")
    make_xlsx(path, [("S", "", sheet_xml({}))], parts={"xl/worksheets/sheet1.xml": xml})


def traversal(path):
    make_xlsx(path, [("S", "", sheet_xml({"A1": "a"}))],
              parts={"xl/_rels/workbook.xml.rels": rels([("rId1", "worksheet", "../../etc/passwd")])})


def corrupt(path):
    path.write_bytes(b"not a zip")


def encrypted(path):
    path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\0" * 512)


def huge_merge(path):
    make_xlsx(path, [("S", "", sheet_xml({"A1": "a"}, merges=["A1:XFD1048576"]))])


@pytest.mark.parametrize("make,reason", [(bomb, "压缩比"), (entity, "DTD"), (utf16, "DTD"), (traversal, "越出"),
                                         (corrupt, "损坏"), (encrypted, "加密")])
def test_bad_packages(tmp_path, make, reason):
    make(tmp_path / "bad.xlsx")
    out = read(tmp_path / "bad.xlsx")
    assert out["status"] == "unread" and reason in out["reason"] and not out["anchors"]


def test_limits(tmp_path, monkeypatch):
    huge_merge(tmp_path / "m.xlsx")
    out = read(tmp_path / "m.xlsx")
    assert out["status"] == "partial" and "超限合并" in out["reason"]
    monkeypatch.setattr(workbook, "MAX_CELLS", 3)
    make_xlsx(tmp_path / "c.xlsx", [("S", "", sheet_xml({f"A{i}": i for i in range(1, 9)}))])
    out = read(tmp_path / "c.xlsx")
    assert out["status"] == "partial" and len(out["anchors"]) == 3
    monkeypatch.setattr(workbook, "MAX_SHEETS", 1)
    make_xlsx(tmp_path / "s.xlsx", [(n, "", sheet_xml({"A1": 1})) for n in ("a", "b")])
    assert "工作表数" in read(tmp_path / "s.xlsx")["reason"]


def test_picture_positions(tmp_path):
    reason = read(sample(tmp_path / "p.xlsx"))["reason"]
    assert "1 个图片（B3）" in reason and "请 AI 查看原图或由人补充" in reason
    cells = {"A1": "图", "B2": ("f", '_xlfn.DISPIMG("ID_1",1)', 0)}
    assert "1 个单元格内嵌图片（B2）" in read(make_xlsx(tmp_path / "w.xlsx", [("S", "", sheet_xml(cells))]))["reason"]


# ---------------- 旧版 .xls ----------------
def read_xls(path):
    return inputs.read_file(str(path), None, "F1", lambda p: None)


XLS_CELLS = [(0, 0, "工序号"), (0, 1, "工序名称"), (0, 2, "压力(MPa)"), (0, 3, "节拍"), (0, 4, "日期"),
             (1, 0, 10), (1, 1, "压装衬套"), (1, 2, 0.5), (1, 3, 12, 3), (1, 4, 45352, 1),
             (2, 2, "0.6~0.8"), (2, 4, 45352.5, 6),
             (3, 0, 20), (3, 1, "旧动作", 4), (3, 2, ("e", 0x17)), (3, 3, ("f", 15.0)),
             (4, 0, 30), (4, 1, "检验"), (4, 2, 0.25, 2), (4, 3, True)]


def test_xls_reads_like_xlsx(tmp_path):
    pytest.importorskip("xlrd")
    drawn = xls.rec(0xEC, xls.anchor(6, 1)) + xls.obj(8, 1) + xls.rec(0xEC, xls.anchor(8, 2)) + xls.obj(5, 2)
    path = xls.make_xls(tmp_path / "old.xls", [
        ("工艺 表", 0, 0, xls.sheet(XLS_CELLS, [(1, 2, 0, 0), (1, 2, 1, 1)], [3], [3], drawn)),
        ("曲线", 0, 2, xls.sheet()), ("旧版", 1, 0, xls.sheet([(0, 0, "作废")]))])
    row = read_xls(path)
    anchors, facts = row["anchors"], row["facts"]
    assert row["role"] == "process" and row["read_status"] == "partial" and workbook.is_workbook(row)
    for text in ("1 个图片（B7）", "1 个图表或图示（C9）", "请 AI 查看原图或由人补充", "图表 类型工作表未读取", "错误值"):
        assert text in row["reason"]
    assert facts["cell_text"]["工艺 表!E2"] == "2024-03-01" and facts["cell_text"]["工艺 表!E3"] == "2024-03-01 12:00:00"
    assert facts["cell_text"]["工艺 表!C5"] == "25.00%" and facts["cell_text"]["工艺 表!D2"] == "12s"
    assert facts["cell_text"]["工艺 表!D4"] == "15" and facts["cell_text"]["工艺 表!D5"] == "TRUE"
    assert facts["cell_text"]["工艺 表!A2"] == "10" and facts["cell_problems"] == {"工艺 表!C4": "错误值"}
    first, second, third, _ = facts["candidates"]
    assert entry(first, "C2")["values"] == [{"nominal": 0.5, "unit": "MPa", "unit_source": "表头"}]
    assert second["continuation_of"] == 2 and entry(second, "A2")["merged"]
    assert third["hidden_row"] and third["struck"] == ["B4"] and third["hidden_cols"] == ["D"]
    assert "隐藏" in anchors["旧版!A1"] and facts["sheets"][0]["hidden_rows"] == "4"
    assert [c["row"] for c in workbook.segments(row)[0]["candidates"]] == [2, 3, 4, 5]


def test_xls_same_result_as_xlsx(tmp_path):
    """同一张表两种格式：候选行、锚点、数值完全一样。"""
    pytest.importorskip("xlrd")
    grid = {(0, 0): "工序号", (0, 1): "工序名称", (0, 2): "节拍(s)", (1, 0): 10, (1, 1): "上料", (1, 2): 3.5,
            (2, 0): 20, (2, 1): "压装", (2, 2): "≤6"}
    old = read_xls(xls.make_xls(tmp_path / "a.xls", [("S", 0, 0, xls.sheet([(*k, v) for k, v in grid.items()]))]))
    cells = {f"{workbook.column_name(c + 1)}{r + 1}": v for (r, c), v in grid.items()}
    new = read(make_xlsx(tmp_path / "a.xlsx", [("S", "", sheet_xml(cells))]))
    assert old["read_status"] == new["status"] == "read"
    assert old["anchors"] == new["anchors"] and old["facts"] == new["facts"]


def test_xls_1904_dates_and_uncalculated_formula(tmp_path):
    pytest.importorskip("xlrd")
    body = xls.sheet([(0, 0, 45352, 1), (0, 1, ("f", None))])
    row = read_xls(xls.make_xls(tmp_path / "d.xls", [("S", 0, 0, body)], date1904=True))
    assert row["anchors"]["S!A1"] == "2028-03-02" and "公式无缓存值（B1）" in row["reason"]


def test_xls_does_not_write_to_stdout(tmp_path, capfd):
    pytest.importorskip("xlrd")
    read_xls(xls.make_xls(tmp_path / "s.xls", [("S", 0, 0, xls.sheet([(0, 0, "甲")]))]))
    assert capfd.readouterr() == ("", "")  # 标准输出是 MCP 消息流


def test_bad_xls_is_unread_with_a_reason(tmp_path, monkeypatch):
    pytest.importorskip("xlrd")
    path = tmp_path / "old.xls"
    good = xls.make_xls(path, [("S", 0, 0, xls.sheet([(0, 0, "甲")]))]).read_bytes()
    locked = xls.make_xls(path, [("S", 0, 0, xls.sheet([(0, 0, "甲")]))],
                          before=xls.rec(0x2F, b"\1\0" + b"\1\0\1\0" + b"\0" * 48)).read_bytes()
    for data, reason in ((b"\xd0\xcf\x11\xe0", "损坏"), (good[:1500], "损坏"), (locked, "加密"),
                         (xls.ole(b"\0" * 100, "EncryptedPackage"), "加密"), (xls.ole(b"\0" * 100, "WordDocument"), "不是 Excel"),
                         ("<html><table>".encode(), "网页")):
        path.write_bytes(data)
        row = read_xls(path)
        assert row["read_status"] == "unread" and reason in row["reason"] and not row["anchors"], (reason, row["reason"])
    path.write_bytes(good)
    monkeypatch.setitem(sys.modules, "xlrd", None)
    assert "缺少 xlrd" in read_xls(path)["reason"]


# ---------------- 经工具 ----------------
@pytest.fixture(autouse=True)
def templates(tmp_path):
    flow.write_module(tmp_path / "templates")
    modules.configure_roots([modules.ModuleRoot(tmp_path / "templates")])
    catalog.use(None)
    yield
    modules.configure_roots()
    catalog.use(None)


def make_policy(tmp):
    path = tmp / "policy.yaml"
    path.write_text(json.dumps({"read_allow": [str(tmp / "in")]}), encoding="utf-8")
    (tmp / "in").mkdir(exist_ok=True)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    service = CadService.from_config(None, str(make_policy(tmp_path)), str(tmp_path / "ws"))
    monkeypatch.setattr(server, "_svc", service)
    return tmp_path


def call(name, arguments):
    tool = server.mcp._tool_manager.get_tool(name)
    return getattr(server, name)(**tool.fn_metadata.validate_arguments(arguments))


FLOW_SHEET = "工艺 表"


def flow_files(tmp):
    flow.write_step(tmp / "product.step")
    cells = {"A1": "节拍要求", "B1": "≤30s",
             "A2": "工序号", "B2": "工序名称", "C2": "作业内容", "D2": "节拍(s)", "E2": "压力(MPa)", "F2": "检验要求",
             "A3": 10, "B3": "承托", "C3": "承托工件，工件下方通过料道", "D3": 10, "E3": "0.5±0.1",
             "A4": 20, "B4": "定位", "C4": "在支架上定位工件", "D4": 10, "F4": "定位后工件不晃动",
             "A5": 30, "B5": "贴标", "C5": "贴标签"}
    make_xlsx(tmp / "process.xlsx", [(FLOW_SHEET, "", sheet_xml(cells))])
    return [{"path": str(tmp / "product.step")}, {"path": str(tmp / "process.xlsx")}]


def anchor(cell):
    return f"F2#{FLOW_SHEET}!{cell}"


def flow_requirements():
    req = flow.requirements()
    for process, row in zip(req["processes"], (3, 4)):
        process["anchors"] = [anchor(f"C{row}")]
    req["takt"] = flow.value(30, unit="s", anchor=anchor("B1"))
    req["datums"][0]["anchor"] = anchor("C3")
    req["acceptance"][0]["anchor"] = anchor("F4")
    return req


def check_findings(req):
    current = call("cad_project_get", dict(project="Demo", part="requirements")) \
        if call("cad_project_get", dict(project="Demo")).get("objects", {}).get("requirements") else {}
    assert call("cad_project_put", dict(project="Demo", kind="requirements", value=req,
                                        base_digest=current.get("digest")))["ok"]
    return call("cad_project_check", {"project": "Demo"})["findings"]


def test_cell_checks_and_missed_rows(env):
    assert call("cad_project_begin", dict(project="Demo", files=flow_files(env / "in")))["ok"]
    req = flow_requirements()
    q = lambda value, unit, cell, **extra: flow.value(value, unit=unit, anchor=anchor(cell), **extra)
    req["processes"][0]["quantities"] = {"nominal": q(0.5, "MPa", "E3"), "upper": q(0.6, "MPa", "E3"),
                                         "time": q(10, "s", "D3")}
    rows = check_findings(req)
    # B1 是“≤30s”、E3 是“0.5±0.1”：填上限要提示取的是哪一端，不当作一致
    assert {(f["path"], f["code"]) for f in rows if f["code"].startswith("cell_")} == {
        ("requirements.takt", "cell_bound"), ("requirements.processes[0].quantities.upper", "cell_bound")}
    missed, = [f for f in rows if f["code"] == "process_row_unreferenced"]
    assert missed["level"] == "warning" and "第 5 行" in missed["message"]

    req["takt"]["value"] = 25
    req["processes"][0]["quantities"] = {"value": q(0.8, "MPa", "E3"), "unit": q(0.5, "kPa", "E3"),
                                         "text": q(1, "", "B3")}
    req["processes"][1]["quantities"] = {"computed": flow.value(99, unit="s", origin="calculated", anchor=anchor("D4"),
                                                                basis="10×9.9=99")}
    rows = check_findings(req)
    bad = {f["path"]: f["level"] for f in rows if f["code"].startswith("cell_")}
    assert bad == {"requirements.takt": "error", "requirements.processes[0].quantities.value": "error",
                   "requirements.processes[0].quantities.unit": "error",
                   "requirements.processes[0].quantities.text": "error"}


def test_text_inputs_are_checked_against_their_paragraph(env):
    assert call("cad_project_begin", dict(project="Demo", files=flow.inputs(env / "in")))["ok"]
    req = flow.requirements()
    req["takt"]["value"] = 12
    rows = check_findings(req)
    assert [(f["path"], f["level"]) for f in rows if f["code"] == "cell_mismatch"] == [("requirements.takt", "error")]
    assert "process_row_unreferenced" not in {f["code"] for f in rows}


def test_large_sheet_is_summarised_and_paged(env):
    cells = {"A1": "工序号", "B1": "工序名称", "C1": "作业内容"}
    for i in range(2, 602):
        cells.update({f"A{i}": i, f"B{i}": f"工序{i}", f"C{i}": "装配并确认" * 4})
    make_xlsx(env / "in" / "big.xlsx", [("大 表", "", sheet_xml(cells))])
    begun = call("cad_project_begin", dict(project="Demo", files=[{"path": str(env / "in" / "big.xlsx")}]))
    facts = begun["files"][0]["facts"]
    assert facts["candidate_count"] == 600 and facts["tables"][0]["candidate_rows"] == "2-601"
    assert len(json.dumps(begun, ensure_ascii=False)) < 8000
    whole = call("cad_project_get", dict(project="Demo", part="inputs"))
    assert len(json.dumps(whole, ensure_ascii=False)) < 8000 and whole["value"]["files"][0]["anchor_count"] == 1803
    rows = []
    for number in range(1, facts["segments"] + 1):
        out = call("cad_project_get", dict(project="Demo", part=f"inputs/F1/{number}"))
        assert out["ok"] and len(json.dumps(out, ensure_ascii=False)) < 2 * workbook.SEGMENT_CHARS
        rows += [c["row"] for c in out["value"]["candidates"]]
    assert rows == list(range(2, 602))
    for part in (f"inputs/F1/{facts['segments'] + 1}", "inputs/F9/1"):
        assert call("cad_project_get", dict(project="Demo", part=part))["error"]["code"] == "DOC_NOT_FOUND"


def test_end_to_end_through_mcp_client(tmp_path):
    flow.needs_geometry()
    from anyio.from_thread import start_blocking_portal
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    policy = make_policy(tmp_path)
    connect = stdio_client(StdioServerParameters(command=sys.executable, env=flow.server_env(), args=[
        "-m", "cadmcp.cli", "serve", "--stdio", "--tool-profile", "core", "--workspace", str(tmp_path / "ws"),
        "--policy", str(policy)]))
    with start_blocking_portal() as portal, portal.wrap_async_context_manager(connect) as streams:
        with portal.wrap_async_context_manager(ClientSession(streams[0], streams[1])) as session:
            portal.call(session.initialize)

            def ok(tool, **arguments):
                out = json.loads(portal.call(session.call_tool, tool, arguments).content[0].text)
                assert out.get("ok"), (tool, out)
                return out

            begun = ok("cad_project_begin", project="Demo", files=flow_files(tmp_path / "in"))
            assert [f["read_status"] for f in begun["files"]] == ["read", "read"]
            detail = ok("cad_project_get", project="Demo", part="inputs/F2/1")["value"]
            assert [c["row"] for c in detail["candidates"]] == [3, 4, 5]
            assert f"{FLOW_SHEET}!B1" in detail["other_anchors"]
            ok("cad_project_put", project="Demo", kind="requirements", value=flow_requirements())
            assert flow.approve(tmp_path / "ws", "Demo", "requirements") == 0
            ok("cad_project_put", project="Demo", kind="stations", value=flow.stations())
            ok("cad_project_put", project="Demo", kind="concept", value=flow.concept("module/four-post-support"))
            checked = ok("cad_project_check", project="Demo")
            assert checked["passed"], checked["findings"]
            assert "process_row_unreferenced" in {f["code"] for f in checked["findings"]}
            assert flow.approve(tmp_path / "ws", "Demo", "concept") == 0
            expanded = ok("cad_project_expand", project="Demo")
            change = ok("cad_change_begin", project="Demo")["change_id"]
            built = [ok("cad_build_checked", request=dict(r, change_id=change, dry_run=False))
                     for r in expanded["requests"]]
            kinds = {s["spec"]["kind"] for r in expanded["requests"] for s in r["steps"]}
            assert "drawing" in kinds and all(not b["dry_run"] for b in built)


# ---------------- 带来源数值的统一核对 ----------------
def source(text, **row):
    return dict({"id": "F1", "anchors": {"P1": text}, "facts": {}}, **row)


def judge(value, unit, text, basis="客户给定", row=None, key="P1"):
    out = check.Findings()
    check._client_value(out, "x", value, unit, basis, row or source(text), key, "concept")
    return {(f["level"], f["code"]) for f in out}, " ".join(f["message"] for f in out)


ERROR, BOUND = ("error", "cell_mismatch"), ("warning", "cell_bound")


@pytest.mark.parametrize("value,unit,text,expected", [
    (30, "s", "节拍 30s", set()), (30, "s", "节拍（秒）：３０", set()), (30, "s", "节拍 31s", {ERROR}),
    (30, "s", "按 M30 螺钉", {ERROR}), (30, "s", "节拍三十秒", {ERROR}), (5, "N", "压力 5±0.5N", set()),
    (4.5, "N", "压力 5±0.5N", {BOUND}), (5.5, "N", "压力 5±0.5N", {BOUND}), (4.8, "N", "压力 5±0.5N", {ERROR}),
    (3, "N", "压力 3~5N", {BOUND}), (4, "N", "压力 3~5N", {ERROR}), (45, "s", "节拍≤45s", {BOUND}),
    (30, "s", "节拍≤45s", {ERROR}), (45, "s", "节拍<45s", {ERROR}), (50, "s", "节拍≥50s", {BOUND}),
    (30, "s", "约30秒", {BOUND}), (120, "s", "保压 2min", {("warning", "cell_converted")}),
    (2, "s", "保压 2min", {ERROR}), (5000, "N", "压装力 5kN", {("warning", "cell_converted")}),
    (490.3325, "N", "压装力 50kgf", {("warning", "cell_converted")}), (50, "N", "压装力 50kgf", {ERROR}),
    (500, "N", "压装力 50公斤力", {ERROR}), (0.5, "MPa", "气压 5bar", {("warning", "cell_converted")}),
    (800, "kPa", "气压 0.8 MPa", {("warning", "cell_converted")}), (8, "N·m", "扭矩 8Nm", set()),
    (60, "rpm", "转速 60r/min", set()), (20, "次/分", "节拍 20次/分钟", set()),
    (5, "mm", "行程0,5mm", {("warning", "cell_unverified")}), (1500, "mm", "行程 1,500mm", set())])
def test_value_against_source_text(value, unit, text, expected):
    assert judge(value, unit, text)[0] == expected


def test_conversion_and_bound_messages():
    assert "9.80665" in judge(490.3325, "N", "50kgf")[1]
    assert "没有写明" in judge(45, "s", "≤45s")[1]
    assert "没有写明" not in judge(45, "s", "≤45s", basis="取上限")[1]


@pytest.mark.parametrize("header,unit", [("时间(min)", "min"), ("节拍 min", "min"), ("时间（分）", "min"),
                                         ("时间(sec)", "s"), ("压装力(KGF)", "kgf"), ("压装力(公斤力)", "kgf"),
                                         ("力(kg·f)", "kgf"), ("压装力kN", "kN"), ("扭矩(kgf·cm)", "kgf·cm"),
                                         ("温度(℃)", "°C"), ("转速(次/分)", "次/分"), ("行程", None), ("型号A", None)])
def test_header_units(header, unit):
    assert workbook.header_unit(header) == unit


def sourced_objects():
    """每类带来源的对象各填一个原文里没有的数（777）。"""
    src = dict(origin="client", anchor="F1#P1", basis="客户")
    quantity = dict(value=777.0, unit="s", **src)
    requirements = model.Requirements.model_validate(dict(
        processes=[dict(id="P1", action="a", input_state="i", output_state="o", functions=["f"],
                        anchors=["F1#P1"], quantities={"q": quantity})], takt=quantity))
    stations = model.Stations.model_validate(dict(stations=[dict(id="S1", processes=[dict(id="P1", time=quantity)])]))
    concept = model.Concept.model_validate(dict(instances=[dict(
        id="I1", template="module/base-plate", reason="r", serves=[dict(process="P1", function="f")],
        inputs={"length_mm": dict(value=777.0, **src), "load_is_static": dict(value=True, **src),
                "holes": dict(value=[dict(center_x=0.0, center_y=777.0, screw="M8")], **src)})]))
    plan = layout.Layout.model_validate(dict(
        assembly=dict(name="n", part_no="p", title="t"),
        ground=dict(port="I1.base", origin_mm=[0.0, 0.0, 777.0], rotate_deg=[0.0, 0.0, 0.0], **src),
        products=[dict(id="W", file="F2", datums=[dict(id="D", origin_mm=[777.0, 0.0, 0.0], normal=[0.0, 0.0, 1.0],
                                                      x_dir=[1.0, 0.0, 0.0], **src)], **src)]))
    return dict(requirements=requirements, stations=stations, concept=concept, layout=plan)


def test_every_client_number_is_checked():
    out = check.Findings()
    check._values(out, sourced_objects(), [source("无数字")])
    assert {f["path"] for f in out if f["code"] == "cell_mismatch"} == {
        "requirements.takt", "requirements.processes[0].quantities.q", "stations.stations[0].processes[0].time",
        "concept.instances[0].inputs.length_mm", "concept.instances[0].inputs.holes.value[0].center_y",
        "layout.ground.origin_mm[2]", "layout.products[0].datums[0].origin_mm[0]"}


def subclasses(kind):
    return [x for c in kind.__subclasses__() for x in (c, *subclasses(c))]


def test_no_sourced_field_escapes_the_walk():
    """模型里新增任何带数值的字段都会被核对；要免核对必须登记到 check._DIRECTIONS。"""
    class Added(model._Sourced):
        new_gap: float
        nested: list[tuple[float, float]]

    item = Added(origin="client", anchor="F1#P1", basis="b", new_gap=0.0, nested=[(3.0, 0.0)])
    assert [(sub, value) for sub, value, _ in check._numbers(item, {})] == [(".new_gap", 0.0), (".nested[0][0]", 3.0)]
    for kind in subclasses(model._Sourced):
        if kind is Added or kind.__module__ == __name__:
            continue
        for name, field in kind.model_fields.items():
            if "float" not in str(field.annotation) or name in check._DIRECTIONS:
                continue
            probe = [777.0] if "list" in str(field.annotation) else 777.0
            fake = kind.model_construct(**{name: probe})
            for other in kind.model_fields:
                if other != name:
                    fake.__dict__[other] = None
            assert 777.0 in [v for _, v, _ in check._numbers(fake, {})], f"{kind.__name__}.{name}"


def test_calculated_needs_anchor_and_formula():
    def codes(**extra):
        req = sourced_objects()["requirements"]
        req.takt = model.Quantity(value=15.0, unit="s", origin="calculated", **extra)
        req.processes[0].quantities = {}
        out = check.Findings()
        check._values(out, {"requirements": req}, [source("节拍 30s")])
        return [f["code"] for f in out]

    assert codes(basis="估计") == ["calculation_unverified"]
    assert codes(basis="30÷2=15") == ["calculation_unverified"]
    assert codes(anchor="F1#P1", basis="两件一拍") == ["calculation_unverified"]
    assert codes(anchor="F1#P1", basis="30÷2=15") == []
    assert "calculation_unverified" in check.EXCEPTIONS


# ---------------- 不静默丢行 ----------------
def table_read(tmp_path, rows, merges=(), styles=None, fill=()):
    cells = {f"{workbook.column_name(c)}{r}": v for r, row in enumerate(rows, 1)
             for c, v in enumerate(row, 1) if v is not None}
    for ref in fill:
        cells[ref] = ("style", 7, cells.get(ref))
    return read(make_xlsx(tmp_path / "g.xlsx", [("S", "", sheet_xml(cells, merges))],
                          parts={"xl/styles.xml": styles} if styles else None))


HEAD = ["工序号", "工序名称", "作业内容", "节拍(s)"]
# (名称, 行, 合并, 工序行号, 状态)
SHEETS = [
    ("中英混排", [["Op No.\n工序号", "Operation 工序名称", "Description", "CT(s)"], ["OP10", "Load 上料", "place", 5],
              ["OP20", "Press 压装", "press to stop", 8]], (), {2, 3}, "read"),
    ("合并工位列", [["工位", *HEAD], ["ST1", 10, "上料", "放料", 3], [None, 20, "压装", "压入", 5], ["ST2", 30, "检测", "读数", 4]],
              ("A2:A3",), {2, 3, 4}, "read"),
    ("同一工序多行参数", [HEAD, [10, "锁付", "拧紧 8N·m", 6], [None, None, "复拧 10N·m"], [None, None, "划线标记"]],
                  ("A2:A4", "B2:B4", "D2:D4"), {2, 3, 4}, "read"),
    ("参数行未合并", [HEAD, [10, "锁付", "拧紧", 6], [None, None, "复拧确认"]], (), {2, 3}, "partial"),
    ("备注跨行", [HEAD, [10, "上料", "放料", 3], ["备注：本页节拍不含换型时间"], [20, "下料", "取走", 3]], ("A3:D3",), {2, 4}, "read"),
    ("分节标题", [HEAD, ["一、装配段"], [10, "上料", "放料", 3], ["二、检测段"], [20, "检测", "读数", 3]], (), {3, 5}, "read"),
    ("签字栏两格式", [HEAD, [10, "上料", "放料", 3], ["编制", "张三", "审核", "李四"], ["批准：", None, "日期：2026-01-05"]],
               (), {2}, "read"),
    ("名为校对和批准的工序", [HEAD, [10, "校对", "相机对位", 3], [20, "批准", "扫码放行", 2]], (), {2, 3}, "read"),
    ("合计几种写法", [HEAD, [10, "上料", "放料", 3], [None, "小 计", None, 3], ["本工位合计", None, None, 3], [None, "总工时", None, 3]],
               (), {2}, "read"),
    ("两张表头不同的表", [HEAD, [10, "上料", "放料", 3], [], ["序号", "动作", "设备", "备注"], [1, "返修", "气批", "无"]],
                 (), {2, 5}, "read"),
    ("第二张表头不认识", [HEAD, [10, "上料", "放料", 3], [], ["编号", "项目", "出力", "保压"], ["A", "顶升", 20, 2]],
                 (), {2, 5}, "partial"),
    ("分页重复表头", [HEAD, [10, "上料", "放料", 3], HEAD, [20, "下料", "取走", 3]], (), {2, 4}, "read"),
    ("整行一格但拿不准", [HEAD, [10, "上料", "放料", 3], [None, "清洗吹干"]], (), {2, 3}, "partial"),
    ("中间列的合并续行", [HEAD, [10, "压装", "放衬套", 3], [None, None, "压到位保压3s"]], ("A2:A3", "B2:B3", "C3:D3"), {2, 3}, "read"),
]


@pytest.mark.parametrize("rows,merges,expected,status", [x[1:] for x in SHEETS], ids=[x[0] for x in SHEETS])
def test_realistic_sheets(tmp_path, rows, merges, expected, status):
    out = table_read(tmp_path, rows, merges)
    facts = out["facts"]
    assert {c["row"] for c in facts["candidates"]} == expected
    assert out["status"] == status, out["reason"]
    for table in facts["tables"]:  # 对账：数据区行数 = 候选行 + 跳过行
        assert table["data_rows"] == table["rows"] + len(table["skipped"])
        assert all(x["reason"] and x["text"] for x in table["skipped"])
    listed = {x["row"] for part in workbook.segments(dict(id="F1", facts=facts, anchors=out["anchors"]))
              for x in part.get("skipped_rows", [])}
    assert listed == {x["row"] for t in facts["tables"] for x in t["skipped"]}


def test_unrecognised_second_header_drops_columns_and_units(tmp_path):
    out = table_read(tmp_path, [["序号", "动作", "压装力(N)", "时间(s)"], [1, "压", 100, 3], [],
                                ["编号", "项目", "气缸出力", "保压"], ["A", "顶升", 20, 2]])
    second = out["facts"]["tables"][1]
    assert second["unrecognised"] and {(c["role"], c["unit"]) for c in second["columns"]} == {("other", None)}
    assert out["anchors"]["S!C5"].startswith("气缸出力：20") and "第 4 行" in out["reason"]
    assert out["facts"]["cell_values"]["S!C5"][0]["unit"] is None


def test_side_by_side_tables_need_their_own_references(env):
    cells = {"A1": "工序号", "B1": "工序名称", "D1": "工序号", "E1": "工序名称",
             "A2": 10, "B2": "左上料", "D2": 50, "E2": "右压装"}
    make_xlsx(env / "in" / "two.xlsx", [("S", "", sheet_xml(cells))])
    assert call("cad_project_begin", dict(project="Demo", files=[{"path": str(env / "in" / "two.xlsx")}]))["ok"]
    req = flow.requirements()
    for process in req["processes"]:
        process["anchors"] = ["F1#S!B2"]
    missed, = [f for f in check_findings(req) if f["code"] == "process_row_unreferenced"]
    assert "第 2 行" in missed["message"]
    req["processes"][1]["anchors"] = ["F1#S!E2"]
    assert not [f for f in check_findings(req) if f["code"] == "process_row_unreferenced"]


@pytest.mark.parametrize("rows", [[["工序号", 10, 20], ["工序名称", "上料", "压装"], ["节拍(s)", 3, 5]],
                                  [["工序号", "OP10", "OP20"], ["工序名称", "上料", "压装"]]])
def test_transposed_table_is_reported(tmp_path, rows):
    out = table_read(tmp_path, rows)
    assert out["status"] == "partial" and "横向" in out["reason"]


def test_fill_colours_are_reported(tmp_path):
    styles = STYLES.replace("<cellXfs", '<fills count="2"><fill/><fill><patternFill patternType="solid">'
                            '<fgColor rgb="FFFF0000"/></patternFill></fill></fills><cellXfs').replace(
        '<cellXfs count="7">', '<cellXfs count="8">').replace("</cellXfs>", '<xf numFmtId="0" fillId="1"/></cellXfs>')
    rows = [HEAD, [10, "上料", "放料", 3], [20, "下料", "取走", 3]]
    out = table_read(tmp_path, rows, styles=styles, fill=["B3"])
    assert out["status"] == "partial" and "颜色未读取" in out["reason"]
    assert "颜色" not in table_read(tmp_path, rows, styles=styles, fill=["A1", "B1"])["reason"]  # 只给表头上色


def random_sheet(rng):
    """造一张表，返回 (行, 合并, 工序行号, 非工序行号)。"""
    names = ["上料", "定位", "压装", "锁付", "点胶", "固化", "检测", "下料", "校对", "批准", "审核", "汇总检查",
             "总计数器安装", "清洗工序", "贴标", "Press fit", "扫码", "翻转", "备注打印", "合计装置装配"]
    contents = ["放入料道", "气缸压入到位", "拧紧两颗螺钉", "相机拍照纠偏", "扫码比对MES", "超声清洗内容", "按样件", "place part"]
    heads = [HEAD, ["序号", "动作", "设备", "备注"], ["工序号", "工序内容", "设备名称", "节拍(s)"]]
    rows, merges, real, other = [], [], set(), set()

    def add(row):
        rows.append(row)
        return len(rows)

    if rng.random() < 0.5:
        add(["装配工艺卡"])
    number = 0
    for _ in range(rng.choice([1, 1, 2, 3])):
        head = rng.choice(heads)
        add(list(head))
        for _ in range(rng.randint(2, 7)):
            number += 10
            code = rng.choice([number, f"OP{number}"])
            first = add([code, rng.choice(names), rng.choice(contents), rng.choice([3, "5s", "约8秒", "目视"])])
            real.add(first)
            extra = rng.choice([0, 0, 0, 1, 2])
            for _ in range(extra):  # 同一工序的续行：合并、不合并、整行横向合并
                style = rng.choice(["merged", "loose", "wide"])
                line = add([None, None, rng.choice(contents)] if style != "loose" or rng.random() < 0.5
                           else [None, rng.choice(names), rng.choice(contents)])
                real.add(line)
                if style == "merged":
                    merges.append(f"A{first}:A{line}")
                    break
                if style == "wide":
                    merges.append(f"C{line}:D{line}")
            noise = rng.random()
            if noise < 0.06:
                other.add(add([None, "小计", None, 9]))
            elif noise < 0.10:
                line = add(["备注：以上为参考值"])
                merges.append(f"A{line}:D{line}")
                other.add(line)
            elif noise < 0.14:
                other.add(add(["二、后段"]))
            elif noise < 0.18:
                other.add(add(list(head)))
            elif noise < 0.22:
                add([])
        if rng.random() < 0.4:
            other.add(add(["合计", None, None, 30]))
        if rng.random() < 0.4:
            other.add(add(["编制：张三", None, "审核：李四"]))
        if rng.random() < 0.5:
            add([])
    return rows, merges, real, other


def test_random_sheets_never_drop_a_process_silently(tmp_path):
    rng = random.Random(20261222)
    total = silent = noisy = 0
    for _ in range(300):
        rows, merges, real, other = random_sheet(rng)
        out = table_read(tmp_path, rows, merges)
        facts = out["facts"]
        found = {c["row"] for c in facts["candidates"]}
        headers = {r for t in facts["tables"] for r in t["header_rows"]}
        total += len(real)
        silent += sum(1 for r in real - found if not (out["status"] == "partial" and str(r) in out["reason"]))
        assert not real & headers
        noisy += len(found & other)
        for table in facts["tables"]:
            assert table["data_rows"] == table["rows"] + len(table["skipped"])
    print(f"\n随机造表：工序行 {total}，无提示漏读 {silent}，非工序行误入候选 {noisy}")
    assert total > 2000 and silent == 0 and noisy == 0


# ---------------- 第二张表表头认不出：不得静默沿用单位 ----------------
RARE = ["型号", "料号", "出力", "保压值", "载重", "缸径", "颜色", "厂家", "数量", "公差", "上限", "下限", "点位", "代号",
        "规格", "实测", "扭紧值", "备件", "单价"]


def second_table_sheet(rng):
    """工序表后接一张表头很偏的表。返回 (行, 第二张表的裸数值单元格)。"""
    head = ["工序号", "工序名称", "作业内容", "压装力(N)", "节拍(s)"]
    rows = [list(head)]
    for i in range(rng.randint(1, 5)):
        rows.append([10 * (i + 1), rng.choice(["上料", "压装", "检测"]), "按样件", rng.choice([100, "90N", None]),
                     rng.choice([3, "5s", 8])])
    gap = rng.random() < 0.6
    if gap:
        rows += [[]] * rng.randint(1, 2)
    title = rng.random() < 0.3
    if title:
        rows.append([rng.choice(["气缸清单", "附表1 备件明细", "扭矩记录表", "气缸参数"])])
    cols = sorted(rng.sample(range(6), rng.randint(2, 5)))
    header = [None] * 6
    for c, word in zip(cols, rng.sample(RARE, len(cols))):
        header[c] = word
    rows.append(header)
    cells = []
    text_cols = set(rng.sample(cols, rng.randint(0, len(cols) - 1)))
    label = rng.choice(["文字", "序数"])
    for i in range(rng.randint(1, 5)):
        row = [None] * 6
        for c in cols:
            if c == cols[0]:
                row[c] = f"A{chr(65 + i)}型" if label == "文字" else i + 1
            elif c in text_cols:
                row[c] = rng.choice(["顶升", "气缸", "蓝色"])
            else:
                row[c] = rng.choice([20, 35.5, "12", "5~8"])
                cells.append(f"{workbook.column_name(c + 1)}{len(rows) + 1}")
        rows.append(row)
    return rows, cells


def silent_units(out, cells):
    """第二张表里仍套上了旧表头单位的单元格（有没有别处提示都算误用）。"""
    values = out["facts"]["cell_values"]
    used = [ref for ref in cells if any(x.get("unit_source") == "表头" for x in values.get(f"S!{ref}", []))]
    return used


def test_random_second_tables_never_reuse_units_silently(tmp_path):
    rng = random.Random(20261223)
    checked = bad = 0
    for _ in range(600):
        rows, cells = second_table_sheet(rng)
        out = table_read(tmp_path, rows)
        checked += len(cells)
        bad += len(silent_units(out, cells))
    print(f"\n第二张表裸数值 {checked} 格，无提示误用旧单位 {bad}")
    assert checked > 1000 and bad == 0


def plain_sheet(rng):
    """一张普通工序表：空行、续行、占位文字、分节、合计、签字，没有第二张表。"""
    head = rng.choice([["工序号", "工序名称", "作业内容", "压装力(N)", "节拍(s)"], ["工序名称", "作业内容", "节拍(s)"]])
    rows = [list(head)]
    for i in range(rng.randint(2, 12)):
        row = dict(工序号=10 * (i + 1), 工序名称=rng.choice(["上料", "清洗工序", "检测", "校对"]),
                   作业内容=rng.choice(["放入料道", "相机拍照纠偏", "按样件"]))
        row["压装力(N)"] = rng.choice([100, "90N", "—", "/", None, "按样件压到位"])
        row["节拍(s)"] = rng.choice([3, "5s", "约8秒", "目视", "手动", "待定", "随线"])
        rows.append([row[h] for h in head])
        noise = rng.random()
        if noise < 0.08:
            rows.append([None] * (len(head) - 3) + [None, "复拧确认", None])
        elif noise < 0.14:
            rows.append([])
        elif noise < 0.17:
            rows.append(["二、后段"])
    if rng.random() < 0.5:
        rows.append(["合计", None, 30])
    if rng.random() < 0.5:
        rows.append(["编制：张三", None, "审核：李四"])
    return rows


def test_random_plain_sheets_are_rarely_flagged_as_switched(tmp_path):
    rng = random.Random(7)
    flagged = sum("疑似换了另一张表" in table_read(tmp_path, plain_sheet(rng))["reason"] for _ in range(400))
    print(f"\n普通单表 400 张，误报换表 {flagged}")
    assert flagged <= 8
