"""不开 CAD 的离线解析：PDF 工程图（文字 + 图幅）、DXF（文字、尺寸、图幅范围）、STEP（产品名、近似包围盒）。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from ..geom.step_text import read_step
from .records import sheet_name

PT_MM = 25.4 / 72


def read_pdf(path: Path, rec: dict[str, Any], max_pages: int = 20) -> dict[str, Any]:
    import pypdfium2 as pdfium

    from ..pdf_delivery import _PDFIUM_LOCK

    sheets, texts = [], []
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(path)) as doc:
        for index in range(min(len(doc), max_pages)):
            with closing(doc[index]) as page:
                w, h = page.get_size()
                sheets.append({"size": sheet_name(w * PT_MM, h * PT_MM), "w": round(w * PT_MM), "h": round(h * PT_MM)})
                with closing(page.get_textpage()) as tp:
                    # CAD exports can keep alternative template notes outside the printable page.
                    text = tp.get_text_bounded() or ""
                texts.extend(line.strip() for line in text.replace("\r", "\n").splitlines() if line.strip())
    rec["drawing"] = {"sheets": sheets, "views": [], "dims": [], "notes": texts, "surface_finishes": [], "gtols": []}
    rec["texts"].extend(texts)
    return rec


def _dxf_pairs(path: Path):
    raw = path.read_bytes()
    if raw.startswith(b"AutoCAD Binary DXF"):
        raise ValueError("二进制 DXF 暂不支持，请另存为 ASCII DXF")
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    lines = text.splitlines()
    for i in range(0, len(lines) - 1, 2):
        yield lines[i].strip(), lines[i + 1].strip()


def read_dxf(path: Path, rec: dict[str, Any]) -> dict[str, Any]:
    texts, dims = [], []
    header_var, extmin, extmax, units = None, None, None, None
    entity, fields = None, {}

    def flush():
        if entity in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF"):
            body = "".join(fields.get("3", [])) + "".join(fields.get("1", []))
            if body.strip():
                texts.append(body)
        elif entity == "DIMENSION":
            text = "".join(fields.get("1", []))
            value = fields.get("42", [None])[0]
            dims.append({"kind": "dimension", "value": float(value) if value else None, "text": text})

    for code, value in _dxf_pairs(path):
        if code == "9":
            header_var = value
            continue
        if header_var in ("$EXTMIN", "$EXTMAX") and code in ("10", "20"):
            target = extmin if header_var == "$EXTMIN" else extmax
            target = list(target or [None, None])
            target[0 if code == "10" else 1] = float(value)
            if header_var == "$EXTMIN":
                extmin = target
            else:
                extmax = target
            continue
        if header_var == "$INSUNITS" and code == "70":
            units = int(value)
            header_var = None
            continue
        if code == "0":
            flush()
            entity, fields = value, {}
            header_var = None
        elif entity:
            fields.setdefault(code, []).append(value)
    flush()
    sheets = []
    if extmin and extmax and None not in extmin + extmax:
        scale = {1: 25.4, 4: 1.0, 5: 10.0, 6: 1000.0}.get(units or 4, 1.0)
        w, h = (extmax[0] - extmin[0]) * scale, (extmax[1] - extmin[1]) * scale
        if w > 0 and h > 0:
            sheets.append({"size": sheet_name(w, h), "w": round(w), "h": round(h)})
    from .textmine import clean_mtext

    texts = [clean_mtext(t) for t in texts]
    for d in dims:
        d["text"] = clean_mtext(d["text"])
    rec["drawing"] = {"sheets": sheets, "views": [], "dims": dims, "notes": texts, "surface_finishes": [], "gtols": []}
    rec["texts"].extend(texts + [d["text"] for d in dims if d["text"]])
    return rec


def read_iges(path: Path, rec: dict[str, Any]) -> dict[str, Any]:
    """Inventory the entity types and forms in an IGES fixed-format exchange file."""
    sections, entities = Counter(), Counter()
    previous = b""
    first_type = None
    with path.open("rb") as stream:
        while row := stream.read(80):
            if not row.strip(b" \r\n\t\x1a"):
                break
            section = row[72:73]
            if len(row) != 80 or section not in (b"S", b"G", b"D", b"P", b"T"):
                raise ValueError("IGES requires uncompressed fixed-length records")
            if previous == b"T" or (previous and b"SGDPT".index(section) < b"SGDPT".index(previous)):
                raise ValueError("IGES sections are out of order")
            previous = section
            sections[section] += 1
            if int(row[73:]) != sections[section]:
                raise ValueError("IGES records are out of sequence")
            if section == b"D":
                entity_type = int(row[:8])
                if first_type is None:
                    first_type = entity_type
                elif entity_type != first_type:
                    raise ValueError("IGES directory records do not agree on the entity type")
                else:
                    form = int(row[32:40].strip() or b"0")
                    entities[entity_type, form] += 1
                    first_type = None
            elif section == b"T":
                counts = {row[i:i + 1]: int(row[i + 1:i + 8]) for i in range(0, 32, 8)}
                if counts != {key: sections[key] for key in (b"S", b"G", b"D", b"P")}:
                    raise ValueError("IGES section counts do not match the terminate record")
            while stream.peek(1)[:1] in (b"\r", b"\n"):
                stream.read(1)
    if not sections[b"T"] or first_type is not None or not entities:
        raise ValueError("IGES directory entries or terminate record are missing")
    rec["iges_entities"] = [{"type": kind, "form": form, "count": count}
                            for (kind, form), count in sorted(entities.items())]
    rec["errors"].append("IGES 已读实体目录，几何量测待 CAD 导入")
    return rec


READERS = {"pdf": read_pdf, "dxf": read_dxf, "step": read_step, "igs": read_iges}
