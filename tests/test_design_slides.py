"""PPTX 工艺文件：文字锚点、未读对象的位置，以及主流程不拖进工位个案模块。文件都现写。"""
import io
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from zipfile import ZipFile

import design_flow as flow

from cadmcp import station_input
from cadmcp.design import inputs, slides

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def frame(x, y, tag="a:xfrm"):
    return f'<{tag}><a:off x="{x}" y="{y}"/><a:ext cx="100" cy="100"/></{tag}>'


def label(ident, text):
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{ident}" name="文字"/></p:nvSpPr><p:spPr/><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p>'
            "</p:txBody></p:sp>")


def picture(ident, x=0, y=0, hidden=0):
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="{ident}" name="示意图" hidden="{hidden}"/></p:nvPicPr><p:blipFill/>'
            f"<p:spPr>{frame(x, y)}</p:spPr></p:pic>")


def table(ident, x, y, kind="table"):
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{ident}" name="对象"/></p:nvGraphicFramePr>{frame(x, y, "p:xfrm")}'
            f'<a:graphic><a:graphicData uri="{A.replace("/main", "")}/{kind}"/></a:graphic></p:graphicFrame>')


def deck(*pages):
    out = io.BytesIO()
    with ZipFile(out, "w") as f:
        ids = "".join(f'<p:sldId r:id="r{i}"/>' for i in range(1, len(pages) + 1))
        f.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>{ids}</p:sldIdLst>'
                   '<p:sldSz cx="900" cy="900"/></p:presentation>')
        f.writestr("ppt/_rels/presentation.xml.rels", "<Relationships>" + "".join(
            f'<Relationship Id="r{i}" Type="{R}/slide" Target="slides/slide{i}.xml"/>' for i in range(1, len(pages) + 1))
            + "</Relationships>")
        for i, body in enumerate(pages, 1):
            f.writestr(f"ppt/slides/slide{i}.xml", f'<p:sld xmlns:p="{P}" xmlns:a="{A}" xmlns:mc="{MC}"><p:cSld><p:spTree>'
                       f"{body}</p:spTree></p:cSld></p:sld>")
    return out.getvalue()


def read(tmp_path, *pages):
    path = tmp_path / "flow.pptx"
    path.write_bytes(deck(*pages))
    return inputs.read_file(str(path), None, "F1", lambda p: None)


def test_unread_pictures_tables_and_lines_are_located(tmp_path):
    group = (f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="20"/></p:nvGrpSpPr><p:grpSpPr>{frame(800, 0)}</p:grpSpPr>'
             f"{picture(21, 5, 5)}</p:grpSp>")
    twice = f"<mc:AlternateContent><mc:Choice>{table(30, 400, 400, 'chart')}</mc:Choice><mc:Fallback>{picture(30)}</mc:Fallback></mc:AlternateContent>"
    row = read(tmp_path, label(2, "工序一") + picture(3, 0, 800) + table(4, 400, 0) + group + twice + "<p:cxnSp/><p:cxnSp/>",
               picture(5, 0, 400, hidden=1), label(2, "工序二"))
    assert row["read_status"] == "partial" and set(row["anchors"]) == {"1/2/1", "3/2/1"}
    assert [(x["page"], x["kind"], x.get("place")) for x in row["facts"]["unread_objects"]] == [
        (1, "图片", "左下"), (1, "表格", "上方"), (1, "图片", "右上"), (1, "图表", "正中"), (1, "连线", None), (2, "图片", "左侧")]
    assert "第 1 页有未读的左下的图片（形状 3「示意图」）、上方的表格（形状 4「对象」）" in row["reason"]
    assert "2 条连线" in row["reason"] and "第 2 页有未读的左侧的图片（形状 5「示意图」，隐藏）" in row["reason"]
    assert "请 AI 查看原图或由人补充" in row["reason"]


def test_picture_only_deck_is_unread_but_named(tmp_path):
    row = read(tmp_path, picture(3, 400, 400))
    assert row["read_status"] == "unread" and "第 1 页有未读的正中的图片" in row["reason"]


def test_text_only_deck_lists_no_objects(tmp_path):
    row = read(tmp_path, label(2, "工序一"))
    assert "unread_objects" not in row["facts"] and "请 AI" not in row["reason"]


def test_station_input_shares_the_reader():
    data = deck(label(2, "工序一"), label(7, "工序二"))
    rows = slides.read_slides(data, [2, 1])
    assert rows == {"2/7/1": "工序二", "1/2/1": "工序一"}
    assert station_input.read_slides(data, [2, 1]) == (rows, None) and station_input.slide_text(data, [2, 1]) == rows


CASE = ("station_input", "gateway.station_input", "process_diagram", "station", "station_allocation", "line_plan",
        "drawing_scope")


def test_main_flow_does_not_import_case_modules(tmp_path):
    """全新进程里读 PPTX、交需求和工位、检查；服务入口另外注册个案工具，这里只看设计主流程本身。"""
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "flow.pptx").write_bytes(deck(*(label(2, line) for line in flow.PROCESS_TEXT.splitlines())))
    script = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        from types import SimpleNamespace
        import design_flow as flow
        from cadmcp.gateway import design
        root = Path({str(tmp_path)!r})
        flow.write_module(root / "templates")
        from cadmcp.registry import catalog, modules
        modules.configure_roots([modules.ModuleRoot(root / "templates")])
        catalog.use(None)
        policy = SimpleNamespace(check_read=lambda p: None, workspace_root=str(root / "ws"))
        design._service = lambda: SimpleNamespace(policy=policy, design_root=root / "designs")
        flow.write_step(root / "in" / "product.step")
        out = design.cad_project_begin("Demo", [design.InputRef(path=str(root / "in" / n)) for n in ("product.step", "flow.pptx")])
        assert out["ok"] and out["files"][1]["anchors"] == 5, out
        text = lambda v: {{k: text(x) for k, x in v.items()}} if isinstance(v, dict) else [text(x) for x in v] if isinstance(
            v, list) else "F2#" + v[4:] + "/2/1" if isinstance(v, str) and v.startswith("F2#P") else v
        for kind, value in (("requirements", flow.requirements()), ("stations", flow.stations()), ("concept", flow.concept())):
            out = design.cad_project_put("Demo", kind, text(value))
            assert out["ok"], out
        assert "findings" in design.cad_project_check("Demo")
        print([m for m in {CASE!r} if "cadmcp." + m in sys.modules])
    """)
    env = flow.server_env()
    env["PYTHONPATH"] += os.pathsep + str(Path(__file__).parent)
    done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "[]"
