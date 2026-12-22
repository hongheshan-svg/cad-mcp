"""不开 CAD 的离线解析：PDF 工程图（文字 + 图幅）、DXF（文字、尺寸、图幅范围）、STEP（产品名、近似包围盒）。"""
from __future__ import annotations

import math
import re
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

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


_STEP_TOKENS = re.compile(rb"/\*|\*/|['\";]")
_STEP_ENTITY = re.compile(rb"#(?P<id>\d+)\s*=\s*(?:(?P<name>\w+)\s*)?\(\s*")
_STEP_STRING = rb"'((?:[^']|'')*)'"
_STEP_NUMBER = rb"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?)"
_POINT = re.compile(_STEP_STRING + rb"\s*,\s*\(\s*" + rb"\s*,\s*".join([_STEP_NUMBER] * 3) + rb"\s*\)")
_PRODUCT = re.compile(_STEP_STRING + rb"\s*,\s*" + _STEP_STRING + rb"\s*,")
_SI_LENGTH = re.compile(rb"\b(?:SI_UNIT|SUNT)\s*\(\s*(\$|\.[A-Z]+\.)\s*,\s*\.METRE\.\s*\)")
_STEP_CONTEXT_DIM = re.compile(rb"\b(?:GEOMETRIC_REPRESENTATION_CONTEXT|GMRPCN)\s*\(\s*([123])\s*\)")
_STEP_SHEET_CONTEXT = re.compile(_STEP_STRING + rb"\s*,\s*\(\s*(?:#\d+(?:\s*,\s*#\d+)*)?\s*\)\s*,\s*#(\d+)\s*,")
_STEP_CONVERTED_LENGTH = re.compile(rb"\b(?:CONVERSION_BASED_UNIT|CNBSUN)\s*\(")
_STEP_LENGTH_UNIT = re.compile(rb"\b(?:LENGTH_UNIT|LNGUNT)\s*\(")
_MM_PER_METRE_PREFIX = {b"$": 1000.0, b".KILO.": 1e6, b".DECI.": 100.0, b".CENTI.": 10.0,
                        b".MILLI.": 1.0, b".MICRO.": 0.001, b".NANO.": 0.000001}


def _step_statements(stream, max_bytes: int, *, strict=False):
    """Yield complete exchange statements, ignoring line delimiters and comments."""
    quoted = None
    comment = False
    statement = []
    carry = b""
    remaining = max_bytes
    buffered = 0
    while remaining > 0 and (data := stream.read(min(256 * 1024, remaining))):
        remaining -= len(data)
        chunk = carry + data.replace(b"\r", b"").replace(b"\n", b"")
        # Keep a potential comment delimiter's first byte across chunk boundaries.
        if chunk.endswith((b"/", b"*")) and not chunk.endswith((b"/*", b"*/")):
            carry, chunk = chunk[-1:], chunk[:-1]
        else:
            carry = b""
        start = 0
        for match in _STEP_TOKENS.finditer(chunk):
            token = match[0]
            if comment:
                if token == b"*/":
                    start = match.end()
                    comment = False
            elif quoted:
                if token == quoted:
                    quoted = None
            elif token in (b"'", b'"'):
                quoted = token
            elif token == b"/*":
                statement.append(chunk[start:match.start()] + b" ")
                comment = True
            elif token == b";":
                statement.append(chunk[start:match.start()])
                yield b"".join(statement).strip()
                statement.clear()
                buffered = 0
                start = match.end()
        if not comment and start < len(chunk):
            statement.append(chunk[start:])
        if strict:
            # Account for unfinished records and comment fragments across reads.
            buffered += len(chunk) - start
            if buffered > 8 * 1024**2 or len(statement) > 65536:
                raise ValueError("STEP statement too large")
    if strict and (remaining or carry or comment or quoted or b"".join(statement).strip()):
        raise ValueError("incomplete STEP stream or invalid STEP footer")


def read_step(path: Path, rec: dict[str, Any], max_bytes: int = 200 * 2**20) -> dict[str, Any]:
    lo, hi = [float("inf")] * 3, [float("-inf")] * 3
    products, prefixes, contexts, sheet_contexts = [], set(), {}, []
    converted_length = complete = has_3d_points = False
    usages = 0
    with path.open("rb") as stream:
        statements = _step_statements(stream, max_bytes)
        if next(statements, b"").removeprefix(b"\xef\xbb\xbf") != b"ISO-10303-21":
            raise ValueError("STEP 缺少 ISO-10303-21 文件头或文件为空")
        for statement in statements:
            if statement == b"END-ISO-10303-21":
                complete = True
                break
            entity = _STEP_ENTITY.match(statement)
            if not entity:
                continue
            name = entity['name']
            if name in (b"CARTESIAN_POINT", b"CRTPNT") and (match := _POINT.match(statement, entity.end())):
                has_3d_points = True
                for i, v in enumerate(match.groups()[1:]):
                    x = float(v)
                    lo[i], hi[i] = min(lo[i], x), max(hi[i], x)
            elif name in (b"PRODUCT", b"PRDCT") and (match := _PRODUCT.match(statement, entity.end())):
                products.append(match[1].replace(b"''", b"'").decode("utf-8", errors="replace"))
            elif name in (b"NEXT_ASSEMBLY_USAGE_OCCURRENCE", b"NAUO"):
                usages += 1
            elif name in (b"DRAWING_SHEET_REVISION", b"DRSHRV"):
                match = _STEP_SHEET_CONTEXT.match(statement, entity.end())
                sheet_contexts.append(match[2].lstrip(b"0") if match else None)
            elif name in (None, b"SI_UNIT", b"SUNT", b"GEOMETRIC_REPRESENTATION_CONTEXT", b"GMRPCN"):
                if match := _SI_LENGTH.search(statement):
                    prefixes.add(match[1])
                if match := _STEP_CONTEXT_DIM.search(statement):
                    contexts[entity['id'].lstrip(b"0")] = int(match[1])
                converted_length |= bool(_STEP_CONVERTED_LENGTH.search(statement) and _STEP_LENGTH_UNIT.search(statement))
    if not complete:
        rec["errors"].append(f"STEP 达到读取上限（{max_bytes} 字节）" if rec.get("size", 0) > max_bytes
                             else "STEP 缺少 END-ISO-10303-21 结束标记")
    if (complete and sheet_contexts and not has_3d_points and not products
            and all(contexts.get(context) == 2 for context in sheet_contexts)):
        rec["kind"] = "drawing"
        rec["step_drawing"] = {"sheet_revision_count": len(sheet_contexts), "coordinate_dimension": 2}
    elif products:
        rec["texts"].extend(products[:50])
        if len(products) > 1 or usages:
            # PRODUCT order is arbitrary. Independent products can share a file
            # without a single installed occurrence. Never infer a BOM from that list.
            rec["kind"] = "assembly" if usages else "model"
            rec["step_structure"] = {"product_count": len(products), "usage_count": usages,
                                     "complete": complete, "tree_verified": False}
            rec.pop("components", None)
            rec["properties"].pop("product", None)
        else:
            rec["properties"]["product"] = products[0]
            rec["kind"] = "part"
    if complete and len(prefixes) == 1 and not converted_length and (scale := _MM_PER_METRE_PREFIX.get(next(iter(prefixes)))):
        if all(map(math.isfinite, lo + hi)) and any(h > low for low, h in zip(lo, hi)):
            rec["bbox_mm"] = [round((h - low) * scale, 2) for low, h in zip(lo, hi)]
            rec["bbox_approx"] = True  # 包含定位点，未应用装配变换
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
