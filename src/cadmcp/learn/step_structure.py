"""Conservative product structure reader for STEP files using simple NAUO entities.

Only the product/formation/definition/usage chain is checked. Context records,
geometry, placements and BOM exclusions are outside this comparison.
"""
from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from io import BytesIO
from pathlib import Path

from ..geom.step_text import _STEP_ENTITY, _step_statements

MAX_STEP_BYTES = 128 * 1024**2
MAX_TREE_BYTES = 3 * 1024**3
_MAX_ROWS = 100_000
_MAX_DEPTH = 128
_MAX_PATH_ITEMS = 1_000_000

# Match fields positionally. A reference in an ID, description or designator
# must never become an assembly link. Ignore unrelated strings' encodings.
_STRING = rb"'(?:[^']++|'')*+'"
_OPT = rb"(?:" + _STRING + rb"|\$)"
_REF = rb"#([0-9]{1,12})"
_PRODUCT = b"PRODUCT"
_FORM = b"PRODUCT_DEFINITION_FORMATION"
_SOURCE = b"PRODUCT_DEFINITION_FORMATION_WITH_SPECIFIED_SOURCE"
_DEF = b"PRODUCT_DEFINITION"
_USE = b"NEXT_ASSEMBLY_USAGE_OCCURRENCE"


def _fields(*patterns):
    return re.compile(rb"\s*,\s*".join(patterns) + rb"\s*\)")


_PATTERNS = {
    _PRODUCT: _fields(b"(" + _STRING + b")", b"(" + _STRING + b")", _OPT,
                      rb"\(\s*#\d+(?:\s*,\s*#\d+)*\s*\)"),
    _FORM: _fields(_STRING, _OPT, _REF),
    _SOURCE: _fields(_STRING, _OPT, _REF, rb"\.[A-Z_]+\."),
    _DEF: _fields(_STRING, _OPT, _REF, rb"#\d+"),
    # Some exporters omit the relationship label. Both positional definition
    # references are still required, and the name comes from PRODUCT.
    _USE: _fields(_STRING, _OPT, _OPT, _REF, _REF, _OPT),
}
_ESCAPE = re.compile(r"\\\\|\\X\\([A-Fa-f0-9]{2})|\\X([24])\\([A-Fa-f0-9]+)\\X0\\|\\")
_OTHER_USAGE = re.compile(rb"[A-Z_]*ASSEMBLY_[A-Z_]*USAGE[A-Z_]*|[A-Z_]*USAGE_OCCURRENCE|NAUO")
_COMPLEX_STRUCTURE = re.compile(rb"\b(?:" + _OTHER_USAGE.pattern + rb"|PRODUCT_DEFINITION|PRODUCT)\s*\(", re.I)
_END = re.compile(rb"END-ISO-10303-21\s*;(?:\s++|/\*.*?\*/)*+\Z", re.S)


def _name(identifier: bytes, name: bytes) -> str:
    raw = name[1:-1] if name[1:-1].strip() else identifier[1:-1]
    return _unescape(raw.replace(b"''", b"'").decode("utf-8"))


def _unescape(text: str) -> str:
    def decode(m):
        if m[1]:
            return chr(int(m[1], 16))
        if m[2]:
            encoding = "utf-16-be" if m[2] == "2" else "utf-32-be"
            return bytes.fromhex(m[3]).decode(encoding)
        if m[0] == "\\\\":
            return "\\"
        raise ValueError("unsupported STEP product name escape")

    value = _ESCAPE.sub(decode, text)
    if not value.strip() or len(value) > 1024 or not value.isprintable():
        raise ValueError("invalid STEP product name")
    return value


def _entities(data, *, _visit=None):
    """Use the same comment and quote handling as the offline inventory."""
    yield from _stream_entities(BytesIO(data), len(data), _visit=_visit)
    if not _END.search(data):
        raise ValueError("missing or invalid STEP footer")


def _stream_entities(stream, size, *, _visit=None, _header=None):
    statements = _step_statements(stream, size, strict=True)
    if next(statements, b"").removeprefix(b"\xef\xbb\xbf") != b"ISO-10303-21":
        raise ValueError("missing STEP header")
    if next(statements, None) != b"HEADER":
        raise ValueError("missing STEP HEADER section")
    for s in statements:
        if s == b"ENDSEC":
            break
        if s.startswith(b"#") or s == b"DATA":
            raise ValueError("unexpected STEP data in header")
        if _header is not None:
            _header(s)
    if next(statements, None) != b"DATA":
        raise ValueError("missing STEP DATA section")
    # Typical commercial exports number millions of unrelated geometry records
    # consecutively. Track duplicate IDs without keeping the geometry in memory.
    # One bit per ID, with bounded overflow for sparse numbering.
    seen = bytearray(min(max(size // 64 + 1, 65536), 32 * 1024**2))
    sparse = set()
    for s in statements:
        if s == b"ENDSEC":
            break
        match = _STEP_ENTITY.match(s)
        if not match or len(match["id"]) > 12 or not s.endswith(b")"):
            raise ValueError("invalid STEP entity")
        key = int(match["id"])
        index, bit = divmod(key, 8)
        if index < len(seen):
            mask = 1 << bit
            if seen[index] & mask:
                raise ValueError(f"duplicate STEP entity #{key}")
            seen[index] |= mask
        else:
            if len(sparse) >= 250_000 or key in sparse:
                raise ValueError("duplicate STEP entity or excessive sparse IDs")
            sparse.add(key)
        kind = match["name"]
        if _visit is not None:
            _visit(key, kind, s)
        if kind not in _PATTERNS:
            if kind is None:
                if _COMPLEX_STRUCTURE.search(re.sub(_STRING, b"", s)):
                    raise ValueError("unsupported complex STEP assembly entity")
            elif kind != kind.upper() or _OTHER_USAGE.fullmatch(kind):
                raise ValueError("unsupported STEP assembly entity")
            continue
        if len(s) > 65536 or not (fields := _PATTERNS[kind].fullmatch(s, match.end())):
            raise ValueError(f"unsupported STEP structure at #{key}")
        yield key, kind, fields.groups()
    else:
        raise ValueError("incomplete STEP DATA section")
    if next(statements, None) != b"END-ISO-10303-21" or next(statements, None) is not None:
        raise ValueError("missing or invalid STEP footer")


def step_occurrences(data: bytes, *, _visit=None) -> list[dict]:
    """Expand shared definitions once per complete path, including the root.

    Paths contain relationship IDs from this file only. Definition IDs are
    separate from product names. Do not collapse distinct IDs with equal names.
    An internal collector can inspect (number, kind, statement) during parsing.
    Discard its observations unless this function returns successfully.
    """
    if not isinstance(data, bytes) or len(data) > MAX_STEP_BYTES:
        raise ValueError("expected STEP bytes up to 128 MiB")
    return _expand(_entities(data, _visit=_visit))


def read_step_tree(path: Path) -> tuple[list[dict], str]:
    """Read a local structure and SHA256 in one pass, without retaining geometry bytes."""
    return _read_tree(path, None)


def review_product_bytes(path: Path) -> dict:
    """Collect decoder candidates without using text as an assembly identity."""
    products = {}

    def collect(key, identifier, name):
        token = f"#{key}"
        selected = name if name[1:-1].strip() else identifier
        raw = selected[1:-1].replace(b"''", b"'")
        candidates = {}
        if len(raw) <= 8192:
            for encoding in ("utf-8", "gbk"):
                try:
                    value = raw.decode(encoding)
                    if value.encode(encoding) == raw:
                        candidates[encoding] = _unescape(value)
                except ValueError:
                    continue
        products[token] = dict(identifier_hex=identifier.hex(), name_hex=name.hex(),
                               selected="name" if selected is name else "identifier",
                               candidates=candidates, requires_review=True)
        return token

    rows, digest = _read_tree(path, collect)
    for row in rows:
        row["product"] = row.pop("name")
    return dict(sha256={"step": digest}, products=products, occurrences=rows,
                scope="product_bytes_only", identity_verified=False, production_release=False)


def _read_tree(path, collect, *, _visit=None, _header=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not 0 < before.st_size <= MAX_TREE_BYTES:
            raise ValueError("expected a STEP file up to 3 GiB")

        class Reader:
            def read(self, n):
                block = stream.read(n)
                digest.update(block)
                return block

        rows = _expand(_stream_entities(Reader(), before.st_size, _visit=_visit, _header=_header), collect)
        after = path.stat()
        if (stream.read(1) or not os.path.samestat(before, after)
                or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns):
            raise ValueError("STEP file changed during structural read")
    return rows, digest.hexdigest()


def _expand(entities, collect=None):
    products, formations, definitions = {}, {}, {}
    product_bytes = 0
    children = defaultdict(list)
    targets = set()
    for i, (key, kind, fields) in enumerate(entities):
        if i >= 4 * _MAX_ROWS:
            raise ValueError("STEP structure too large")
        if kind == _PRODUCT:
            product_bytes += len(fields[0]) + len(fields[1])
            if product_bytes > 16 * 1024**2:
                raise ValueError("STEP product names too large")
            products[key] = _name(*fields) if collect is None else collect(key, *fields)
        elif kind in (_FORM, _SOURCE):
            formations[key] = int(fields[0])
        elif kind == _DEF:
            definitions[key] = int(fields[0])
        else:
            parent, child = map(int, fields)
            children[parent].append((f"#{key}", child))
            targets.add(child)

    if not children:
        raise ValueError("expected a STEP assembly")
    if (set(definitions.values()) != formations.keys() or set(formations.values()) != products.keys()
            or children.keys() | targets != definitions.keys()):
        raise ValueError("unresolved or unused STEP structure reference")
    roots = definitions.keys() - targets
    if len(roots) != 1:
        raise ValueError("STEP structure must have one root")
    names = {key: products[formations[form]] for key, form in definitions.items()}

    rows = []
    reached, active = set(), set()
    path_items = 0

    def walk(node, path):
        nonlocal path_items
        if node in active:
            raise ValueError("circular STEP assembly")
        path_items += len(path)
        if len(rows) >= _MAX_ROWS or len(path) > _MAX_DEPTH or path_items > _MAX_PATH_ITEMS:
            raise ValueError("STEP expansion limit exceeded")
        rows.append({"path": path, "name": names[node], "definition": f"#{node}"})
        active.add(node)
        reached.add(node)
        for link, child in children.get(node, ()):
            walk(child, [*path, link])
        active.remove(node)

    walk(roots.pop(), [])
    if reached != definitions.keys():
        raise ValueError("unreachable STEP structure")
    return rows
