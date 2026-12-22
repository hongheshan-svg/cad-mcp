"""读 PPTX 幻灯片：形状里的文字（给锚点），以及没有读取的图片、表格、图表和连线的位置。"""
from __future__ import annotations

import io
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


_KINDS = {"table": "表格", "chart": "图表", "chartex": "图表", "diagram": "SmartArt 图示", "ole": "嵌入对象"}


def _place(xfrm, size) -> str | None:
    """对象中心落在页面九宫格的哪一格。"""
    off, ext = (None, None) if xfrm is None else (xfrm.find(_A + "off"), xfrm.find(_A + "ext"))
    if off is None or ext is None or not all(size):
        return None
    try:
        x, y = ((int(off.get(p, 0)) + int(ext.get(s, 0)) / 2) / whole for p, s, whole in zip("xy", ("cx", "cy"), size))
    except ValueError:
        return None
    row, col = ("上" if y < 1 / 3 else "下" if y > 2 / 3 else ""), ("左" if x < 1 / 3 else "右" if x > 2 / 3 else "")
    return col + row if row and col else f"{row}方" if row else f"{col}侧" if col else "正中"


def unread_objects(slide, page, size) -> list[dict]:
    """一页里没有读取的对象：图片、图片填充、表格、图表、图示、嵌入对象、媒体和连线。

    组合内的对象按最外层组合的位置算；隐藏的对象也列出并注明。"""
    out: list[dict] = []
    lines = 0

    def add(kind, node, box, hidden):
        meta = next(node.iter(_P + "cNvPr"), None)
        meta = {} if meta is None else meta
        row = dict(page=page, kind=kind, shape=meta.get("id"), name=meta.get("name"), place=box)
        if hidden or meta.get("hidden", "0") not in ("0", "false"):
            row["hidden"] = True
        out.append({k: v for k, v in row.items() if v})

    def walk(parent, outer, hidden):
        nonlocal lines
        for node in parent:
            name = node.tag.rpartition("}")[2]
            if name == "AlternateContent":  # 同一对象的新旧两种写法，只算一次
                walk(node[0] if len(node) else node, outer, hidden)
            elif name == "grpSp":
                meta = node.find(f"{_P}nvGrpSpPr/{_P}cNvPr")
                off = hidden or (meta is not None and meta.get("hidden", "0") not in ("0", "false"))
                walk(node, outer or _place(node.find(f"{_P}grpSpPr/{_A}xfrm"), size), off)
            elif name == "graphicFrame":
                data = node.find(f"{_A}graphic/{_A}graphicData")
                uri = "" if data is None else data.get("uri", "").rpartition("/")[2]
                add(_KINDS.get(uri, "图形对象"), node, outer or _place(node.find(_P + "xfrm"), size), hidden)
            elif name in ("pic", "sp"):
                media = [x for x in node.iter() if x.tag in (_A + "videoFile", _A + "audioFile")]
                fill = node.find(f"{_P}spPr/{_A}blipFill")
                if name == "pic" or fill is not None:
                    add("音视频" if media else "图片" if name == "pic" else "图片填充的形状", node,
                        outer or _place(node.find(f"{_P}spPr/{_A}xfrm"), size), hidden)
            elif name == "cxnSp":
                lines += 1

    back = slide.find(f"{_P}cSld/{_P}bg")
    if back is not None and next(back.iter(_A + "blip"), None) is not None:
        out.append(dict(page=page, kind="背景图片"))
    tree = slide.find(f"{_P}cSld/{_P}spTree")
    if tree is not None:
        walk(tree, None, False)
    if lines:
        out.append(dict(page=page, kind="连线", count=lines))
    return out


def describe(items: list[dict]) -> str:
    """一页未读对象的一句话。"""
    texts = []
    for x in items:
        if "count" in x:
            texts.append(f"{x['count']} 条{x['kind']}")
            continue
        notes = [f"形状 {x['shape']}" if "shape" in x else "", f"「{x['name'][:40]}」" if "name" in x else "",
                 "，隐藏" if "hidden" in x else ""]
        texts.append((f"{x['place']}的" if "place" in x else "") + x["kind"] + (f"（{''.join(notes)}）" if any(notes) else ""))
    shown = texts if len(texts) <= 12 else [*texts[:12], f"另有 {len(texts) - 12} 处"]
    return f"第 {items[0]['page']} 页有未读的{'、'.join(shown)}"


def read_slides(data, pages, visit=None):
    """Source paragraphs of the selected slides, keyed page/shape/paragraph, in XML order.

    visit(slide, page, rows, skip) runs after each slide; skip holds elements inside hidden groups.
    """
    rows = {}
    with ZipFile(io.BytesIO(data)) as archive:
        files = archive.namelist()
        if len(files) > 10000 or len(files) != len(set(files)):
            raise ValueError("ambiguous or oversized slide archive")
        remaining = 24 << 20

        def xml(name):
            nonlocal remaining
            if name not in files or archive.getinfo(name).file_size > min(4 << 20, remaining):
                raise ValueError("missing or oversized presentation part")
            raw = archive.read(name)
            remaining -= len(raw)
            if b"\x00" in raw or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                raise ValueError("unsupported XML encoding or declaration")
            return ET.fromstring(raw.decode("utf-8-sig"))

        deck = xml("ppt/presentation.xml")
        ids = deck.findall(f"{_P}sldIdLst/{_P}sldId")
        links = {}
        for rel in xml("ppt/_rels/presentation.xml.rels"):
            rid = rel.get("Id")
            if not rid or rid in links:
                raise ValueError("ambiguous relationship")
            links[rid] = rel
        if len(pages) != len(set(pages)) or any(not 1 <= n <= len(ids) for n in pages):
            raise ValueError("duplicate or invalid slide number")
        total = 0
        for page in pages:
            rel = links.get(ids[page-1].get(f"{{{_REL}}}id"))
            if (rel is None or rel.get("Type") != _REL + "/slide"
                    or rel.get("TargetMode", "Internal") != "Internal"
                    or not re.fullmatch(r"slides/slide\d+\.xml", rel.get("Target", ""))):
                raise ValueError("invalid slide target")
            slide = xml("ppt/" + rel.get("Target"))
            if slide.tag != _P+"sld" or slide.get("show", "1") not in ("1", "true"):
                raise ValueError("hidden or invalid slide")
            seen = set()
            skip = set()
            for group in slide.iter(_P + "grpSp"):
                meta = group.find(f"{_P}nvGrpSpPr/{_P}cNvPr")
                if meta is None or meta.get("hidden", "0") not in ("0", "false"):
                    skip.update(group.iter(_P + "sp"))
                    skip.update(group.iter(_P + "cxnSp"))
            for shape in slide.iter(_P+"sp"):
                if shape in skip:
                    continue
                meta = shape.find(f"{_P}nvSpPr/{_P}cNvPr")
                if meta is None or meta.get("hidden", "0") not in ("0", "false"):
                    continue
                key = meta.get("id", "")
                if not key.isdecimal() or key in seen:
                    raise ValueError("invalid or duplicate shape ID")
                seen.add(key)
                for index, para in enumerate(shape.findall(f"{_P}txBody/{_A}p"), 1):
                    text = "".join(t.text or "" for t in para.iter(_A+"t")).strip()
                    if text:
                        total += len(text)
                        if total > 64000 or len(rows) >= 2000:
                            raise ValueError("select fewer slides")
                        rows[f"{page}/{key}/{index}"] = text
            if visit:
                visit(slide, page, rows, skip)
    if not rows:
        raise ValueError("no process text in selected slide shapes")
    return rows
