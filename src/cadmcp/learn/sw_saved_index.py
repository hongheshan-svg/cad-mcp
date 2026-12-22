"""Read bounded, saved SolidWorks search fields through the Windows IFilter."""

import re
from collections import Counter, defaultdict
from html import unescape
from pathlib import Path

from .production_titles import legacy_property_names
from .records import CODE_KEYS, MATERIAL_KEYS, TITLE_KEYS, drawing_path_key


_SOLIDWORKS = "{6A9EEB69-672C-4B73-B1F3-A6EF662CF3C2}"
_SYSTEM = "{B725F130-47EF-101A-A5F1-02608C9EEBAC}"
_FIELDS = {101: "configurations", 102: "component_text", 103: "feature_text", 104: "cut_list_text", 105: "note_text",
           107: "material", 109: "description", 110: "project", 201: "sketch_text", 203: "sheet_text",
           204: "attribute_text", 206: "extrusion_text"}
_PROPERTY_LABELS = {}
for _key in (*CODE_KEYS, *TITLE_KEYS, *MATERIAL_KEYS,
             "项目号", "Project", "数量", "Quantity", "版本", "Revision", "表面处理", "处理", "SurfaceTreatment"):
    _PROPERTY_LABELS.setdefault(_key.casefold(), _key)
_END_PROPERTIES = re.compile(r"(?:Attribute|Material|Configuration|Extrusion|Feature|HoleWizard|Sketch):\s*\Z", re.I)
_FORMULA = re.compile(r'\$PRP|\bSW-[^@\r\n]*@', re.I)
_PLACEHOLDERS = {"na", "n/a", "-", "图样代号", "图样名称", "not specified", "未指定"}
_LEGACY_FIELDS = {**_PROPERTY_LABELS,
                  **{name.casefold(): name for name in ("ARTICLE", "STANDARD", "REMARK", "MODEL", "LENGTH")}}
_MAX_FIELD = 65536


def saved_component_names(record: dict) -> list[str]:
    """Preserve spelling, instance suffixes and repeats. Do not infer model paths."""
    index = record.get("saved_index", {})
    if (record.get("read_level") != "saved_index" or record.get("source") != "solidworks"
            or record.get("kind") != "assembly" or record.get("errors")
            or set(index.get("truncated_fields", ())) & {"component_text", "chunk_count"}):
        return []
    text = index.get("text_fields", {}).get("component_text", "")
    return [name for line in text.splitlines() if (name := line.partition("\t")[0].strip())]


def compare_component_names(native: dict, saved: dict) -> dict | None:
    """Compare instance-name multisets for the same file snapshot, never certify BOM quantities."""
    if (native.get("source") != "solidworks" or native.get("kind") != "assembly"
            or native.get("read_level") in {"saved_index", "drawing_reference"}
            or native.get("errors") or not native.get("components")
            or not native.get("abs") or not saved.get("abs")
            or drawing_path_key(native["abs"]) != drawing_path_key(saved["abs"])
            or any(native.get(k) is None or native[k] != saved.get(k) for k in ("size", "mtime"))):
        return None
    names = saved_component_names(saved)
    observed = [row.get("name", "").strip() for row in native["components"]]
    if not names or not all(observed):
        return None
    a, b = Counter(names), Counter(observed)
    return {"status": "same_names" if a == b else "review", "saved_count": len(names),
            "native_count": len(observed), "only_saved": sorted((a - b).elements()),
            "only_native": sorted((b - a).elements())}


def _clean(value: str) -> str:
    return unescape(value).replace("\x00", "").strip()


def _properties(text: str) -> dict[str, str]:
    candidates = defaultdict(set)
    lines = [line.strip() for line in text.splitlines()]
    for line, value in zip(lines, lines[1:]):
        if _END_PROPERTIES.fullmatch(line):
            break
        if not line.endswith((":", "：")) or not (label := _PROPERTY_LABELS.get(line[:-1].casefold())):
            continue
        if (value and value.strip('“”"').casefold() not in _PLACEHOLDERS
                and not value.endswith((":", "：")) and not _FORMULA.search(value)):
            candidates[label].add(value)
    return {label: next(iter(values)) for label, values in candidates.items() if len(values) == 1}


def _read_text(reader, end_codes, com_error, max_field_chars):
    pieces, length = [], 0
    while length < max_field_chars:
        try:
            value = reader.GetText(min(4096, max_field_chars - length))
        except com_error as error:
            if error.hresult & 0xFFFFFFFF in end_codes:
                break
            raise
        if not value:
            break
        pieces.append(value)
        length += len(value)
    return _clean("".join(pieces)), length >= max_field_chars


def read_saved_index(path: Path, *, max_field_chars: int = _MAX_FIELD) -> dict:
    """Return saved text and property evidence without opening a CAD document."""
    from pywintypes import com_error
    from win32com.ifilter import ifilter

    if not 0 < max_field_chars <= 1_048_576:
        raise ValueError("saved-index field limit must be between 1 and 1,048,576 characters")
    end_text = {code & 0xFFFFFFFF for code in (ifilter.FILTER_E_NO_MORE_TEXT, ifilter.FILTER_E_NO_TEXT)}
    end_chunks = ifilter.FILTER_E_END_OF_CHUNKS & 0xFFFFFFFF
    reader = ifilter.LoadIFilter(str(path))
    reader.Init(ifilter.IFILTER_INIT_APPLY_INDEX_ATTRIBUTES | ifilter.IFILTER_INIT_APPLY_OTHER_ATTRIBUTES)
    fields = {}
    clipped = []
    for _ in range(512):
        try:
            chunk = reader.GetChunk()
        except com_error as error:
            if error.hresult & 0xFFFFFFFF == end_chunks:
                break
            raise
        set_id, code = chunk[4]
        namespace = str(set_id).upper()
        field = _FIELDS.get(code) if namespace == _SOLIDWORKS else None
        if namespace == _SYSTEM and code == 19:
            field = "document_text"
        if chunk[2] & ifilter.CHUNK_VALUE:
            data = reader.GetValue()
            if not field:
                continue
            value = _clean(data[:max_field_chars]) if isinstance(data, str) else ""
            truncated = isinstance(data, str) and len(data) > max_field_chars
        elif chunk[2] & ifilter.CHUNK_TEXT:
            value, truncated = _read_text(reader, end_text, com_error, max_field_chars)
            if not field:
                continue
        else:
            continue
        if value and field not in fields:
            fields[field] = value
        if truncated:
            clipped.append(field)
    else:
        clipped.append("chunk_count")
    props = _properties(fields.pop("document_text", ""))
    if (description := fields.get("description")) and description.casefold() not in _PLACEHOLDERS:
        props.setdefault("Description", description)
    if fields.get("project"):
        props.setdefault("Project", fields["project"])
    materials = list(dict.fromkeys(line.strip() for line in fields.get("material", "").splitlines()
                                   if line.strip() and not _FORMULA.search(line)))
    assigned = [name for name in materials if not re.search(r"未指定|not specified|unspecified", name, re.I)]
    material = assigned[0] if len(materials) == len(assigned) == 1 else ""
    return {"properties": props, "material": material, "text_fields": fields, "truncated_fields": clipped}


def read_legacy_properties(path: Path) -> dict:
    """Recover explicit names and values from a legacy compound document's public property set."""
    import pythoncom
    from pywintypes import com_error
    from win32com.storagecon import STGM_READ, STGM_SHARE_DENY_WRITE, STGM_SHARE_EXCLUSIVE

    result = {"properties": {}, "material": "", "text_fields": {}, "truncated_fields": [],
              "method": "ole_property_sets"}
    with path.open("rb") as stream:
        if stream.read(8) != bytes.fromhex("d0cf11e0a1b11ae1"):
            return result
    storage = pythoncom.StgOpenStorage(str(path), None, STGM_READ | STGM_SHARE_DENY_WRITE)
    store = storage.QueryInterface(pythoncom.IID_IPropertySetStorage)
    try:
        custom = store.Open(pythoncom.FMTID_UserDefinedProperties, STGM_READ | STGM_SHARE_EXCLUSIVE)
    except com_error as error:
        if error.hresult & 0xFFFFFFFF not in {0x80030002, 0x80070490}:
            raise
        return result
    wanted = {**_LEGACY_FIELDS, **{name.casefold(): name for name in legacy_property_names()}}
    entries = [(name, pid) for name, pid, _ in custom.Enum() if name and name.casefold() in wanted]
    values = custom.ReadMultiple([pid for _, pid in entries]) if entries else ()
    candidates = defaultdict(set)
    for (name, _), raw in zip(entries, values, strict=True):
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            continue
        value = _clean(str(raw))[:_MAX_FIELD]
        if value and value.casefold() not in _PLACEHOLDERS and not _FORMULA.search(value):
            candidates[wanted[name.casefold()]].add(value)
    result['properties'] = {name: next(iter(values)) for name, values in candidates.items() if len(values) == 1}
    return result
