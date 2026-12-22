"""Extract locatable drawing evidence from LibreDWG's native JSON output."""

from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryFile

from .textmine import clean_mtext


_TEXT_ENTITIES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
_BLOCK_ENTITIES = {"BLOCK", "ENDBLK", "SEQEND"}
_EXTERNAL_ENTITIES = {"IMAGE", "PDFUNDERLAY", "DGNUNDERLAY", "DWFUNDERLAY", "ACAD_PROXY_ENTITY"}
_MM_PER_UNIT = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}
_UNICODE = re.compile(r"\\U\+([a-fA-F0-9]{4})")
_NONFINITE_PATTERN = r'"(?:\\.|[^"\\])*"|(?<![\w.])[+-]?(?:nan|inf(?:inity)?)(?![\w.])'
_DWG_NONFINITE = re.compile(_NONFINITE_PATTERN, re.IGNORECASE)
_DWG_NONFINITE_BYTES = re.compile(_NONFINITE_PATTERN.encode("ascii"), re.IGNORECASE)
_NUMBERS = (int, float, Decimal)


def _handle(row, key):
    ref = row.get(key)
    if not isinstance(ref, list) or not ref:
        return None
    return ref[-1] or None


def _text(raw):
    if not isinstance(raw, str):
        return ""
    decoded = _UNICODE.sub(lambda match: chr(int(match[1], 16)), raw)
    if re.search(r"[\ud800-\udfff]", decoded):
        decoded = decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return clean_mtext(decoded).strip()


def _entity_text(row):
    return _text(row.get("text") or row.get("text_value") or row.get("default_value"))


def _point(value):
    if isinstance(value, list) and len(value) in (2, 3) and all(isinstance(c, _NUMBERS) and math.isfinite(c) for c in value):
        return [float(c) if isinstance(c, Decimal) else c for c in value]
    return None


def _location(row, blocks, layers):
    owner = _handle(row, "ownerhandle")
    space = blocks.get(owner, {}).get("name")
    if not space:
        space = {1: "paper", 2: "model"}.get(row.get("entmode"), "unassigned")
    result = {"handle": _handle(row, "handle"), "space": space,
              "layer": layers.get(_handle(row, "layer"), "")}
    if position := _point(row.get("text_midpt") or row.get("ins_pt")):
        result["position"] = position
    return result


def _dimension(row, blocks, owned, entities_by_handle, layers, ambiguous_handles):
    block_id = _handle(row, "block")
    block = blocks.get(block_id, {})
    if explicit := block.get("entities"):
        handles = [ref[-1] for ref in explicit if isinstance(ref, list) and ref]
        ambiguous = block_id in ambiguous_handles or any(handle in ambiguous_handles for handle in handles)
        block_rows = [entities_by_handle.get(handle, {}) for handle in handles] if not ambiguous else ()
    else:
        block_rows = owned.get(block_id, ())
        ambiguous = block_id in ambiguous_handles or any(_handle(item, "handle") in ambiguous_handles for item in block_rows)
        if ambiguous:
            block_rows = ()
    parts = [_entity_text(item) for item in block_rows if item.get("entity") in _TEXT_ENTITIES and not item.get("invisible")]
    override = _text(row.get("user_text"))
    display = "".join(parts) or (override if "<>" not in override else "")
    value = row.get("act_measurement")
    if not isinstance(value, _NUMBERS) or not math.isfinite(value) or value == -1.0:
        value = None
    elif isinstance(value, Decimal):
        value = float(value)
    return {**_location(row, blocks, layers), "kind": row["entity"], "value": value, "text": display,
            "override": override, "block": block_id,
            "text_basis": "dimension_block" if any(parts) else "override" if display else "unresolved",
            **({"ambiguous_dimension_block": True} if ambiguous else {}),
            **({"text_fragments": parts} if len(parts) > 1 else {})}


def read_dwg_json(path: Path, record: dict) -> dict:
    """Keep stored values, display fragments, locations and paper definitions distinct."""
    nonfinite = 0

    def missing_number(_):
        nonlocal nonfinite
        nonfinite += 1
        return None

    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw, parse_constant=missing_number)
    except json.JSONDecodeError:
        # The native reader may write C's lowercase nan inside a transform.
        def normalize(match):
            value = match[0]
            if value.startswith('"'):
                return value
            missing_number(value)
            return "null"

        nonfinite = 0
        data = json.loads(_DWG_NONFINITE.sub(normalize, raw))
    del raw
    return _read_objects(data.get("OBJECTS", ()), data.get("HEADER", {}), data.get("FILEHEADER", {}), record, nonfinite)


def _read_objects(rows, header, file_header, record, nonfinite=0):
    counts = Counter()
    entity_handles = set()
    duplicate_handles = set()
    layers, blocks, layouts = {}, {}, []
    display_entities, display_by_handle, owned = [], {}, defaultdict(list)
    dimension_blocks = set()
    for row in rows:
        kind = row.get("entity")
        object_type = row.get("object")
        is_entity = kind and kind not in _BLOCK_ENTITIES
        handle = _handle(row, "handle")
        if handle and (is_entity or object_type in {"LAYER", "BLOCK_HEADER"}):
            if handle in entity_handles:
                duplicate_handles.add(handle)
            entity_handles.add(handle)
        if is_entity:
            counts[kind] += 1
            if kind.startswith("DIMENSION"):
                dimension_blocks.add(_handle(row, "block"))
                display_entities.append(row)
            elif kind in _TEXT_ENTITIES:
                display_entities.append(row)
                if handle:
                    display_by_handle[handle] = row
                if owner := _handle(row, "ownerhandle"):
                    owned[owner].append(row)
        elif object_type == "LAYER":
            layers[handle] = row.get("name") or ""
        elif object_type == "BLOCK_HEADER":
            blocks[handle] = row
        elif object_type == "LAYOUT":
            paper = [row.get("plotsettings.paper_width"), row.get("plotsettings.paper_height")]
            layouts.append({"name": row.get("layout_name", ""), "tab_order": row.get("tab_order"),
                            "paper_setting": [float(value) if isinstance(value, Decimal) else value for value in paper]})
    if not counts:
        raise ValueError("LibreDWG returned no drawing entities")
    del entity_handles
    for handle in duplicate_handles:
        layers.pop(handle, None)
        blocks.pop(handle, None)
    notes, dimensions = [], []
    dimension_blocks.discard(None)
    for row in display_entities:
        if row.get("invisible") or _handle(row, "handle") in duplicate_handles:
            continue
        if row["entity"].startswith("DIMENSION"):
            dimensions.append(_dimension(row, blocks, owned, display_by_handle, layers, duplicate_handles))
        elif row["entity"] in _TEXT_ENTITIES and _handle(row, "ownerhandle") not in dimension_blocks:
            if value := _entity_text(row):
                notes.append({**_location(row, blocks, layers), "text": value})
    xrefs = sorted({row.get("xref_pname") or row.get("name", "") for row in blocks.values()
                    if row.get("blkisxref") or row.get("xrefoverlaid")})
    external = {name: counts[name] for name in sorted(_EXTERNAL_ENTITIES & counts.keys())}
    units = header.get("INSUNITS")
    summary = {"version": file_header.get("version"), "units_code": units,
               "entity_count": sum(counts.values()), "entity_counts": dict(counts), "layer_names": sorted(set(layers.values())),
               "note_count": len(notes), "dimension_count": len(dimensions),
               "dimension_block_count": sum(row["text_basis"] == "dimension_block" for row in dimensions),
               "layouts": layouts,
               "external_references": xrefs, "external_entity_counts": external}
    lower, upper = _point(header.get("EXTMIN")), _point(header.get("EXTMAX"))
    if units in _MM_PER_UNIT and lower and upper and len(lower) == len(upper) and max(upper) < 1e19 and min(lower) > -1e19:
        span = [(high - low) * _MM_PER_UNIT[units] for low, high in zip(lower, upper, strict=True)]
        if all(value >= 0 for value in span) and any(span):
            summary["model_extents_mm"] = span
    record["dwg_drawing"] = summary
    record["drawing"] = {"sheets": [], "notes": [row["text"] for row in notes], "dims": dimensions,
                         "note_details": notes, "printable_tolerance_notes": []}
    record["texts"].extend([row["text"] for row in (*notes, *dimensions) if row["text"]])
    if xrefs or external:
        record["errors"].append("DWG 外部参照、底图或代理图元待原图复核")
    if any("\ufffd" in text for text in record["texts"]):
        record["errors"].append("DWG 部分文字解码待复核")
    if nonfinite:
        record["errors"].append(f"DWG 有 {nonfinite} 项未定义的数值，涉及的坐标或变换待复核")
    if duplicate_handles:
        summary["duplicate_entity_handle_count"] = len(duplicate_handles)
        summary["duplicate_entity_handle_examples"] = sorted(duplicate_handles)[:24]
        record["errors"].append(f"DWG 有 {len(duplicate_handles)} 个重复的图元句柄，相关标注待复核")
    return record


def _normalized_stream(source, target):
    """Repair non-finite tokens in the converter's pretty-printed JSON."""
    nonfinite = 0

    def normalize(match):
        nonlocal nonfinite
        value = match[0]
        if value.startswith(b'"'):
            return value
        nonfinite += 1
        return b"null"

    def write_lines(data):
        lower = data.lower()
        target.write(_DWG_NONFINITE_BYTES.sub(normalize, data) if b"nan" in lower or b"inf" in lower else data)

    # An oversized line can contain an embedded binary value encoded as a string.
    # Keep it intact across chunks so string bytes cannot be changed as JSON tokens.
    limit = 2**20
    tail = b""
    oversized = False
    while chunk := source.read(limit):
        if oversized:
            end = chunk.find(b"\n") + 1
            if end == 0:
                target.write(chunk)
                continue
            target.write(chunk[:end])
            chunk = chunk[end:]
            oversized = False
        data = tail + chunk
        end = data.rfind(b"\n") + 1
        if end:
            write_lines(data[:end])
        tail = data[end:]
        if len(tail) >= limit:
            target.write(tail)
            tail = b""
            oversized = True
    if tail:
        write_lines(tail)
    target.seek(0)
    return nonfinite


def read_dwg_json_stream(path: Path, record: dict) -> dict:
    """Stream large converter output, retaining annotation and layout evidence only."""
    import ijson

    def extract(stream, nonfinite=0):
        file_header = next(ijson.items(stream, "FILEHEADER"), {})
        stream.seek(0)
        header = next(ijson.items(stream, "HEADER"), {})
        stream.seek(0)
        return _read_objects(ijson.items(stream, "OBJECTS.item"), header, file_header, record, nonfinite)

    with path.open("rb") as source:
        try:
            return extract(source)
        except ijson.JSONError as first_error:
            source.seek(0)
            with TemporaryFile(dir=path.parent) as normalized:
                nonfinite = _normalized_stream(source, normalized)
                if not nonfinite:
                    raise ValueError(f"Invalid LibreDWG JSON: {first_error}") from first_error
                try:
                    return extract(normalized, nonfinite)
                except ijson.JSONError as exc:
                    raise ValueError(f"Invalid LibreDWG JSON after normalizing {nonfinite} values: {exc}") from exc
