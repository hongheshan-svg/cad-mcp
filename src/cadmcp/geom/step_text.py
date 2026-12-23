"""STEP 交换文件的文本扫描：不装几何内核也能读产品名、单位、近似包围盒。CAD 无关。

要认面、孔、装配位姿用 step_io / features（需要 OCP）。
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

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
