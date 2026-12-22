"""Read a bounded subset of saved Creo UGC metadata without opening CAD.

Offsets are zero-based bytes in the hashed file. Only the observed uncompressed
text records are supported. TOC framing is checked, not vendor checksums,
regeneration, resolved references, geometry or the truth of saved values.
"""
from __future__ import annotations

import hashlib
from itertools import chain
from pathlib import Path
import re

_LIMIT = 64 * 1024**2
_KINDS = {b"PART": "part", b"ASSEMBLY": "assembly", b"DRAWING": "drawing"}
# Subtypes retain their own identity. A skeleton or manikin segment is not
# evidence of a manufactured item, even when its base document is a PART.
_HEADER = re.compile(rb"#UGC:2 (PART(?:/MANIKIN_SEGMENT|/SKEL_MODEL|/SHEETMETAL)?|"
                     rb"ASSEMBLY(?:/MANIKIN_SEGMENT|/MANIKIN)?|DRAWING) "
                     rb"1905 (?:\d+ ){1,16}([0-9a-f]{8}) \\\n")
_VERSION = re.compile(rb"#Creo +TM +5\.0 +[^\r\n]{1,128} (5\.0\.\d+\.\d+)\n")
# Only plain part / assembly documents and drawing references were checked
# for this older encoding. Never assume the subtype layouts used by Creo 5.
_HEADER_3 = re.compile(rb"#UGC:2 (PART|ASSEMBLY|DRAWING) 1835 (?:\d+ ){1,16}([0-9a-f]{8}) \\\n")
_VERSION_3 = re.compile(rb"#Creo +TM +3\.0 +[^\r\n]{1,128} (M030)\n")
_TOC = re.compile(rb"#UGC_TOC 2 ([1-9]\d{0,3}) 81 17#+\n")
_ROW = re.compile(rb"([!-~]+) ([\da-f]{1,8}) ([\da-f]{1,8}) ([\da-f]{1,8}) "
                  rb"(\d{4}) ([\da-f]+ -?\d+) [\da-f]{4} [\da-f]{4}#+\n")
# Older user-data blocks in manikins can directly abut the next block. Their
# bytes are skipped, never interpreted as a source of engineering properties.
_MANIKIN_TERMINATORS = {b"UD~DHI_ADAM~HTY": 242, b"UD~DHI_ADAM~HNM": 242,
                        b"UD~DHI_ADAM~X3D": 242, b"UD~MECHANICA~PART_TIMESTAMP_WSTR": 241}
_START = {b"BasicText": b"\xe0\x00Sld_BasicText\x00", b"LargeText": b"\xe0\x00Sld_LargeText\x00",
          b"Dwg_Models": b"\xe0\x00Models\x00\xe2\xe0\nmodel_names\x00\xf8"}
_UNIT = re.compile(rb"\xe0\nprincipal_sys_units\x00\xf2([ -~]{1,120})\x00\xe0\x01_principal_sys_units_id\x00")
# Saved string parameters only. Never interpret numeric mass/volume fields.
_FIELDS = {b"DESCRIPTION", b"MATERIAL", b"TREATMENT", b"PROJECT", b"PARTNO", b"REVISION",
           b"QTY", b"MANUFACTURER", b"STANDARD", b"ARTICLE", b"TITLE", b"REMARK"}
_KEY = re.compile(rb"\xe3([A-Z][A-Z0-9_]{1,39})\x00")
_PAIR = re.compile(rb"'\x88[ \x00]\xe33(?:\xe0\nvalue\(s_val\)\x00)?([^\x00]{0,512})\x00"
                   rb"(?:\xf1?\xf7\x14)?\xe3(?:\xf7\x12)?3([^\x00]{0,512})\x00\xf7\x15")
_END = b"#END_OF_UGC\n"


class _Unsupported(ValueError):
    pass


def _sections(data, base, cursor, subtype, encoding=b"1905", *, family=False):
    """Walk linked fixed-width directories, excluding stale/reusable blocks."""
    starts = {**_START, b"FamilyInf": b"\xe0\x00Sld_FamilyInfo\x00"} if family else _START
    found, ranges = {}, []
    expected = None
    for _ in range(16):
        header = _TOC.fullmatch(data[cursor:cursor+81])
        if not header:
            raise ValueError("bad_directory")
        count = int(header[1])
        length = (count+1)*81
        if (expected is not None and length != expected) or cursor+length > len(data):
            raise ValueError("bad_directory_size")
        ranges.append((cursor, cursor+length))
        for j in range(1, count+1):
            off = cursor+j*81
            line = data[off:off+81]
            if j == count and line == b"#"*80+b"\n":
                ranges.sort()
                if ranges[-1][1] != len(data)-len(_END) or any(
                    a[1] != b[0] for a, b in zip(ranges, ranges[1:])
                ):
                    raise ValueError("noncontiguous_directory")
                return found
            row = _ROW.fullmatch(line)
            if not row:
                raise ValueError("bad_directory_entry")
            name = row[1]
            start = base+int(row[2], 16)
            size = int(row[3], 16)
            if j == count:
                if name != b"NEXT_TOC_ENTRY" or start <= cursor or not size:
                    raise ValueError("bad_directory_link")
                cursor, expected = start, size
                break
            end = start+size
            if not size or start < base or end >= len(data):
                raise ValueError("bad_section_bounds")
            marker = b"#"+name+b"\n"
            body = start+len(marker)
            if data[end:end+2] == b"#\n":
                ranges.append((start, end+2))
            elif (subtype in (b"MANIKIN", b"MANIKIN_SEGMENT") and name in _MANIKIN_TERMINATORS
                  and row[5] == b"1422" and row[6] == b"9 -1" and end-body == int(row[4], 16)
                  and data.startswith(b"\xe0\x00", body, end) and data[end-1] == _MANIKIN_TERMINATORS[name]
                  and data[end:end+1] == b"#"):
                ranges.append((start, end))
            else:
                raise ValueError("bad_section_bounds")
            if name == b"EMPTY_SPACE_FOR_REUSE":
                continue
            if not data.startswith(marker, start, end):
                raise ValueError("bad_section_marker")
            if name in starts:
                if name in found:
                    raise ValueError("duplicate_text_section")
                if (row[5] != encoding or row[6] != b"9 -1" or end-body != int(row[4], 16)
                        or not data.startswith(starts[name], body, end)):
                    raise _Unsupported("unsupported_text_encoding")
                if data[end-1] != (241 if name == b"Dwg_Models" else 242):
                    raise ValueError("bad_text_terminator")
                found[name] = (body, end)
    raise _Unsupported("too_many_directories")


def _value(raw):
    # Some saved UTF-8 strings have an extra type marker preceding their bytes.
    if raw.startswith(b"\xe8") and len(raw) > 1 and raw[1] >= 192:
        raw = raw[1:]
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return value if value.isprintable() and value.strip() else None


def _properties(data, span, issues):
    seen, fields, offsets = set(), {}, {}
    begin = data.find(b"\xe0\x00symtbl\x00", *span)
    end = data.find(b"\xe0\x00p_sym_data_arr\x00", *span)
    if begin < 0 or end < begin:
        return fields, offsets
    for key in _KEY.finditer(data, begin, end):
        if key[1] not in _FIELDS:
            continue
        name = key[1].decode("ascii")
        if name in seen:
            fields.pop(name, None)
            offsets.pop(name, None)
            issues.append("duplicate_property:"+name)
            continue
        seen.add(name)
        pair = _PAIR.match(data, key.end(), end)
        if not pair or pair[1] != pair[2]:
            issues.append("unverified_property:"+name)
        elif pair[1]:
            value = _value(pair[1])
            if value is None:
                issues.append("invalid_text:"+name)
            else:
                fields[name] = value
                offsets[name] = [pair.start(1), pair.start(2)]
    return fields, offsets


def _models(data, span):
    start, end = span
    start += len(_START[b"Dwg_Models"])
    if end-start < 3 or not 1 <= data[start] <= 127:
        raise _Unsupported("unsupported_model_count")
    names = data[start+1:end-1].split(b"\x00", data[start]+1)
    if len(names) != data[start]+1 or names[-1]:
        raise ValueError("bad_model_count")
    result = []
    for raw in names[:-1]:
        name = _value(raw)
        if not name or len(raw) > 255 or not re.fullmatch(r"[^/\\:]+\.(?:PRT|ASM)", name, re.I):
            raise _Unsupported("unsupported_model_reference")
        result.append(name)
    return result


_FAMILY_NAMES = (
    rb"([A-Za-z0-9_-]{1,127})\x00\xe1{5}"
    rb"%s([A-Za-z0-9_.-]{0,131})\x00%s"
    rb"([A-Za-z0-9_-]{1,127})\x00\xe1{5}\xf7\x0c\x02"
)
_FIRST_MEMBER = re.compile(
    rb"\xe0\x00instances\x00\xf8[\x01-\x7f]\xf7\r\xfb\xe3\xe0\x00user_visible_name\x00\xe3\xf7\x05\x02"
    + _FAMILY_NAMES % (rb"\xe0\nptc_common_name\x00", rb"\xe0\x00drv_tbl_ptr\x00\xe3\xf7\x03\x1f\xe3\x02")
)
_OTHER_MEMBER = re.compile(rb"\xe3\xe3\x02" + _FAMILY_NAMES % (rb"\xf7\x0f", rb"\xe3\x1f\xe3\x02"))


def _family_members(data, span):
    """Observed Creo 5 part family layout. No dimensions or inherited properties."""
    start, end = span
    marker = b"\xe0\x00instances\x00\xf8"
    pos = data.find(marker, start, end)
    first = _FIRST_MEMBER.match(data, pos, end) if pos >= 0 else None
    if not first or data.count(marker, start, end) != 1:
        raise _Unsupported("unsupported_instance_table")
    count = data[pos + len(marker)]
    members = {}
    for match in chain([first], _OTHER_MEMBER.finditer(data, first.end(), end)):
        name, common, generic = (value.decode("ascii").lower() for value in match.groups())
        if (name in members or generic != first[3].decode("ascii").lower() or generic == name
                or common not in ("", name + ".prt") or len(members) >= count):
            raise ValueError("ambiguous_instance_table")
        members[name] = dict(instance=list(match.span(1)), generic=list(match.span(3)))
    if len(members) != count:
        raise _Unsupported("incomplete_instance_table")
    return dict(generic=first[3].decode("ascii").lower(), members=members)


def _extract(data, *, family=False):
    if not data.startswith(b"#UGC:"):
        raise _Unsupported("not_ugc")
    legacy = _HEADER_3.match(data)
    header = legacy or _HEADER.match(data)
    if not header:
        raise _Unsupported("unsupported_ugc_header")
    base = int(header[2], 16)
    if not data.endswith(_END) or base <= header.end() or base >= len(data) or not data.endswith(
        b"#-END_OF_UGC_HEADER\n", 0, base
    ):
        raise ValueError("bad_ugc_framing")
    version = (_VERSION_3 if legacy else _VERSION).match(data, base)
    if not version:
        raise _Unsupported("unsupported_creo_version")
    document, _, subtype = header[1].partition(b"/")
    if family and (legacy or document != b"PART" or subtype):
        raise _Unsupported("unsupported_family_document")
    sections = _sections(data, base, version.end(), subtype, b"1835" if legacy else b"1905", family=family)
    if family and b"FamilyInf" not in sections:
        raise _Unsupported("missing_family_table")
    if legacy and document == b"DRAWING":
        if b"Dwg_Models" not in sections:
            raise _Unsupported("missing_model_table")
        span = sections[b"Dwg_Models"]
        return dict(kind="drawing", subtype=None, version="3.0 M030",
                    drawing_models=_models(data, span), issues=["legacy_references_only"],
                    evidence={"sections": {"Dwg_Models": list(span)}})
    if not {b"BasicText", b"LargeText"} <= sections.keys():
        raise _Unsupported("missing_text_sections")
    kind = _KINDS[document]
    if (kind == "drawing") != (b"Dwg_Models" in sections):
        raise ValueError("drawing_section_mismatch")
    models = _models(data, sections[b"Dwg_Models"]) if kind == "drawing" else []
    issues = []
    units = _UNIT.finditer(data, *sections[b"BasicText"])
    unit = next(units, None)
    if unit is None or next(units, None) is not None:
        raise _Unsupported("missing_or_ambiguous_unit_system")
    if unit[1].strip().lower() == b"custom":
        issues.append("unverified_custom_units")
    props, offsets = _properties(data, sections[b"LargeText"], issues)
    extra = {"family": _family_members(data, sections[b"FamilyInf"])} if family else {}
    return dict(kind=kind, subtype=subtype.decode("ascii") or None, **extra,
                version="3.0 M030" if legacy else version[1].decode("ascii"),
                unit_system=unit[1].decode("ascii"),
                properties=props, drawing_models=models, issues=issues,
                evidence=dict(sections={key.decode(): list(span) for key, span in sections.items()},
                              unit_system=unit.start(1), properties=offsets))


def read_creo_metadata(path: Path | str, *, family=False) -> dict:
    """Identify by content, returning saved fields and provenance, never a CAD survey."""
    path = Path(path)
    result = dict(source="creo", file=str(path), size=None, sha256=None, kind=None, subtype=None, version=None,
                  read_level=None, geometry_verified=False, properties={}, drawing_models=[],
                  unit_system=None, evidence={}, issues=[])
    try:
        result["size"] = path.stat().st_size
        if result["size"] > _LIMIT:
            raise _Unsupported("file_too_large")
        with path.open("rb") as stream:
            data = stream.read(result["size"]+1)
        if len(data) != result["size"]:
            raise ValueError("file_size_changed")
        result["sha256"] = hashlib.sha256(data).hexdigest()
        fields = _extract(data, family=family)
        result.update(fields, status="ok",
                      read_level="saved_metadata" if fields.get("unit_system") else "saved_references")
    except OSError as exc:
        result.update(status="error", issues=[type(exc).__name__])
    except _Unsupported as exc:
        result.update(status="unsupported", issues=[str(exc)])
    except ValueError as exc:
        result.update(status="invalid", issues=[str(exc)])
    return result
