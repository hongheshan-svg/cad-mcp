"""读产品和工艺文件。读到什么记什么；读不了的明确记 unread 或 partial 及原因。"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from ..errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..geom import features, step_io
from . import slides as pptx, surfaces, workbook

MAX_STEP = 200 * 2**20
MAX_TEXT = 2 * 2**20
MAX_PPTX = 100 * 2**20
MAX_PARAGRAPHS = 2000
LOOK = workbook.LOOK
_ROLES = {".step": "product", ".stp": "product", ".pptx": "process", ".txt": "process", ".md": "process",
          ".xlsx": "process", ".xlsm": "process", ".xls": "process"}


def sha256(path: Path) -> str:
    out = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            out.update(chunk)
    return out.hexdigest()


def _shape_facts(shape: Any) -> dict[str, Any]:
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    def count(kind):
        explorer, total = TopExp_Explorer(shape, kind), 0
        while explorer.More():
            total += 1
            explorer.Next()
        return total

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    if box.IsVoid():
        raise ValueError("STEP 里没有几何")
    low, high = box.CornerMin(), box.CornerMax()
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    out = dict(solids=count(TopAbs_SOLID), faces=count(TopAbs_FACE),
               bbox_mm=[round(high.X() - low.X(), 3), round(high.Y() - low.Y(), 3), round(high.Z() - low.Z(), 3)],
               bbox_min_mm=[round(v, 3) + 0.0 for v in (low.X(), low.Y(), low.Z())],
               bbox_max_mm=[round(v, 3) + 0.0 for v in (high.X(), high.Y(), high.Z())])
    if out["solids"]:
        out["volume_mm3"] = round(props.Mass(), 3)
    return out


def _step(path: Path) -> tuple[str, str, dict, dict]:
    from ..geom.step_text import read_step

    rec: dict[str, Any] = {"errors": [], "texts": [], "properties": {}, "size": path.stat().st_size}
    read_step(path, rec, MAX_STEP)
    facts: dict[str, Any] = {}
    if rec["texts"]:
        facts["products"] = rec["texts"][:50]
    if "step_structure" in rec:
        facts["structure"] = rec["step_structure"]
    status, reasons = "read", list(rec["errors"])
    try:
        model = step_io.read_step(path)
        facts.update(_shape_facts(model.shape))
        facts["geometry"] = features.read_features(model, sha256(path))
        reasons += facts["geometry"]["problems"]
    except (CadError, ImportError) as exc:  # 内核整个缺失，或某个子模块加载不了
        if isinstance(exc, ImportError) or exc.code == CAPABILITY_UNSUPPORTED:
            detail = exc.message if isinstance(exc, CadError) else exc.name or exc
            missed = "产品的面、孔" if "solids" in facts else "实体数、精确包络、体积和产品的面、孔"
            reasons.append(f"缺少 OCP（{detail}），未读取{missed}；安装 cadmcp[step] 后重新读取")
            if "bbox_mm" in rec and "bbox_mm" not in facts:
                facts["bbox_mm_from_points"] = rec["bbox_mm"]
        else:
            reasons.append(f"OCP 无法读取该 STEP：{exc.message}")
    except (ValueError, RuntimeError) as exc:
        reasons.append(str(exc))
    if reasons:
        status = "partial" if facts else "unread"
    anchors = {}
    for key, label in (("bbox_mm", "包络 mm"), ("bbox_mm_from_points", "按定位点估算的包络 mm"), ("solids", "实体数"),
                       ("bbox_min_mm", "包络最小角点 mm"), ("bbox_max_mm", "包络最大角点 mm"),
                       ("faces", "面数"), ("volume_mm3", "体积 mm3")):
        if key in facts:
            anchors[key] = f"{label}：{facts[key]}"
    anchors.update({f"product-{i}": name for i, name in enumerate(facts.get("products", []), 1)})
    if "geometry" in facts:
        anchors.update(surfaces.anchors(facts["geometry"]))
    return status, "；".join(reasons), facts, anchors


def _plain(path: Path) -> tuple[str, str, dict, dict]:
    raw = path.read_bytes()[:MAX_TEXT + 1]
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = raw[:MAX_TEXT].decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return "unread", "不是 UTF-8 或 GB18030 文本", {}, {}
    if "\x00" in text:
        return "unread", "含二进制内容", {}, {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    anchors = {f"P{i}": line for i, line in enumerate(lines[:MAX_PARAGRAPHS], 1)}
    cut = len(raw) > MAX_TEXT or len(lines) > MAX_PARAGRAPHS
    return ("partial" if cut else "read" if anchors else "unread",
            "超出读取上限，后面部分未读取" if cut else "" if anchors else "文件为空",
            {"paragraphs": len(anchors), "encoding": encoding}, anchors)


def _pptx(path: Path) -> tuple[str, str, dict, dict]:
    if path.stat().st_size > MAX_PPTX:
        return "unread", "PPTX 超过读取上限", {}, {}
    data = path.read_bytes()
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            if archive.getinfo("ppt/presentation.xml").file_size > 4 << 20:
                raise ValueError("presentation.xml 过大")
            raw = archive.read("ppt/presentation.xml")
        if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
            raise ValueError("不接受带 DTD 的 XML")
        deck = ET.fromstring(raw)
        slides = len(deck.findall(".//{http://schemas.openxmlformats.org/presentationml/2006/main}sldId"))
        frame = deck.find("{http://schemas.openxmlformats.org/presentationml/2006/main}sldSz")
        size = (0, 0) if frame is None else (int(frame.get("cx", 0)), int(frame.get("cy", 0)))
    except (BadZipFile, KeyError, ValueError, ET.ParseError) as exc:
        return "unread", f"无法读取 PPTX：{exc}", {}, {}
    anchors, skipped, objects = {}, [], []

    def visit(slide, page, rows, skip):
        if found := pptx.unread_objects(slide, page, size):
            objects.extend(found)
            skipped.append(pptx.describe(found))

    for page in range(1, min(slides, 200) + 1):
        try:
            rows = pptx.read_slides(data, [page], visit)
        except (ValueError, KeyError, ET.ParseError, BadZipFile) as exc:
            skipped.append(f"第 {page} 页未读取（{exc}）")
            continue
        anchors.update(rows)
    if slides > 200:
        skipped.append("200 页之后未读取")
    note = "只读取了形状里的文字，图片、表格和图示未读取；备注页、版式和母版没有检查"
    reason = "；".join([note, *skipped, *([LOOK] if objects else [])])
    facts = {"slides": slides, "paragraphs": len(anchors)} | ({"unread_objects": objects} if objects else {})
    return ("partial" if anchors else "unread"), reason, facts, anchors


def read_file(path: str, role: str | None, ident: str, check_read) -> dict[str, Any]:
    source = Path(path)
    if not source.is_absolute():
        raise CadError(SPEC_INVALID, f"输入文件须给绝对路径：{path}")
    source = source.resolve()
    check_read(source)
    if not source.is_file():
        raise CadError(DOC_NOT_FOUND, f"没有输入文件 {source}")
    suffix = source.suffix.casefold()
    row = dict(id=ident, path=str(source), role=role or _ROLES.get(suffix, "other"), format=suffix.lstrip("."),
               size=source.stat().st_size, sha256=sha256(source))
    reader = {".step": _step, ".stp": _step, ".pptx": _pptx, ".txt": _plain, ".md": _plain,
              ".xlsx": workbook.read, ".xlsm": workbook.read, ".xls": workbook.read}.get(suffix)
    if reader is None:
        status, reason, facts, anchors = "unread", f"本批不支持读取 {suffix or '无扩展名'} 文件，内容未读取", {}, {}
    else:
        try:
            status, reason, facts, anchors = reader(source)
        except (OSError, ValueError) as exc:
            status, reason, facts, anchors = "unread", f"读取失败：{exc}", {}, {}
    if sha256(source) != row["sha256"]:
        raise CadError(SPEC_INVALID, f"读取期间文件发生变化：{source}")
    return row | dict(read_status=status, reason=reason, facts=facts, anchors=anchors)


def changed_files(value: dict[str, Any]) -> list[str]:
    """磁盘上已变化或不见了的输入文件。"""
    out = []
    for row in value["files"]:
        path = Path(row["path"])
        try:
            same = path.resolve() == path and sha256(path) == row["sha256"]
        except OSError:
            same = False
        if not same:
            out.append(row["path"])
    return out
