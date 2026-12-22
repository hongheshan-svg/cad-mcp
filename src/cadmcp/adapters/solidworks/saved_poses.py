"""Read a bounded subset of saved SW display data, offline, for static review only."""
import hashlib
import math
from pathlib import PureWindowsPath
import re
import struct
import xml.etree.ElementTree as ET
import zlib

from ...ir.assembly_resolve import matmul
from ...stepped_joint import _rigid_matrix

_HEADER = b"\x14\x00\x06\x00\x08\x00"
_NAME = bytes((v >> 4) | ((v & 15) << 4) for v in b"Contents/DisplayLists")
_TEXT = b"\xff\xfe\xff"


def _stream(data, name, limit):
    # Several directory records may use this name. Accept one complete raw
    # deflate stream with its own length and CRC. Never unpack external paths.
    found = None
    budget = limit
    for count, hit in enumerate(re.finditer(re.escape(name), data), 1):
        pos = hit.start() - 26
        if count > 128:
            raise ValueError("too many display records")
        if pos < 0 or not data.startswith(_HEADER, pos):
            continue
        crc, n, size, length, extra = struct.unpack_from("<IIIHH", data, pos+10)
        if length != len(name):
            continue
        start = hit.end()+extra
        budget -= n+size
        if budget < 0 or start+n > len(data):
            raise ValueError("oversized or truncated display record")
        decoder = zlib.decompressobj(-15)
        try:
            raw = decoder.decompress(memoryview(data)[start:start+n], size+1)
        except zlib.error:
            continue
        if not decoder.eof or decoder.unused_data or len(raw) != size or zlib.crc32(raw) != crc:
            continue
        if found is not None:
            raise ValueError("ambiguous saved stream")
        found = raw
    if not found:
        raise ValueError("missing or unsupported saved stream")
    return found


def _display(data):
    return _stream(data, _NAME, 64 << 20)


def _description(data):
    """Require the literal and evaluated document Description on the identified part."""
    name = bytes((v >> 4) | ((v & 15) << 4) for v in b"docProps/custom.xml")
    raw = _stream(data, name, 2 << 20)
    if b"<!DOCTYPE" in raw or b"\0" in raw:
        raise ValueError("unsupported saved properties")
    try:
        root = ET.fromstring(raw.decode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError("invalid saved properties") from exc
    section, = root.findall("./propertySection[@name='UserDefinedProperties']")
    prop, = [p for p in section.findall("property") if p.get("name", "").casefold() == "description"]
    tag = "{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}lpstr"
    value, = prop.findall(tag)
    resolved, = prop.findall("FPVals/"+tag)
    if (prop.get("IsEquation") != "False" or not value.text or not value.text.strip()
            or value.text != resolved.text or len(value.text) > 4096):
        raise ValueError("unconfirmed saved part description")
    return value.text


def _text(raw, start):
    if start+4 > len(raw) or not raw.startswith(_TEXT, start):
        raise ValueError("missing saved label")
    size = raw[start+3]
    pos = start+4
    if size == 255:
        if pos+2 > len(raw):
            raise ValueError("truncated saved label")
        size = int.from_bytes(raw[pos:pos+2], "little")
        pos += 2
    end = pos+2*size
    if size > 4096 or end > len(raw):
        raise ValueError("invalid saved label length")
    return raw[pos:end].decode("utf-16le"), end


def _record(raw, start, description=None):
    flag = raw[start]
    pos = start+1
    rot = struct.unpack_from("<9d", raw, pos) if flag else (1, 0, 0, 0, 1, 0, 0, 0, 1)
    offset = pos+72*flag
    xyz = struct.unpack_from("<3d", raw, offset)
    frame = _rigid_matrix([[*rot[i::3], 1000*xyz[i]] for i in range(3)] + [[0, 0, 0, 1]])
    # The second label may repeat the file stem or the part's Description.
    # A flexible display alias alone is insufficient.
    alias, end = _text(raw, offset+32+83)
    name, end = _text(raw, end+12)
    file, end = _text(raw, end)
    repeat, end = _text(raw, end+68)
    config, _ = _text(raw, end)
    path = PureWindowsPath(file)
    if (not config or not name or repeat not in (name, description) or path.stem != name or
            (alias != config and not re.fullmatch(re.escape(config)+r"-_flexible[0-9]+", alias))):
        raise ValueError("ambiguous saved component or configuration")
    return frame, path.name, config, alias != config, repeat != name


def _read(data, expected, owner, prefix="", *, descriptions=None):
    raw = _display(data)
    found, flexible, described = {}, [], []
    models = {}
    for label, row in expected.items():
        if label.startswith(prefix):
            group = (label.rpartition("/")[0], label.rpartition("@")[2])
            models.setdefault(group, set()).add(PureWindowsPath(row["loaded"]).stem)
    for count, marker in enumerate(re.finditer(_TEXT, raw), 1):
        if count > 500_000:
            raise ValueError("saved label limit exceeded")
        try:
            label, end = _text(raw, marker.start())
        except ValueError:
            continue
        if "@" not in label or end >= len(raw) or raw[end] > 1:
            continue
        # Pattern references also repeat the instance label without a pose.
        stop = end+33+72*raw[end]
        if stop > len(raw) or raw[stop-8:stop] != struct.pack("<d", 1.):
            continue
        row = expected.get(label)
        if row is None:
            group = (label.rpartition("/")[0], label.rpartition("@")[2])
            if group in models and raw.startswith(_TEXT, stop+83):
                _, pos = _text(raw, stop+83)
                if _text(raw, pos+12)[0] in models[group]:
                    raise ValueError("unexpected additional saved instance of a selected model")
            continue
        key = row["instance"]
        frame, name, config, alias, by_description = _record(raw, end, (descriptions or {}).get(key))
        if by_description:
            described.append(key)
        if key in found or name != PureWindowsPath(row["loaded"]).name or config != row["configuration"]:
            raise ValueError("duplicate or mismatched saved instance")
        found[key] = frame
        if alias:
            flexible.append(key)
    if len(found) != len(expected):
        raise ValueError("incomplete saved occurrence poses")
    return found, dict(display_sha256=hashlib.sha256(raw).hexdigest(), flexible=sorted(flexible),
                       description_matches=sorted(described))


def _check_pose(a, b):
    error = math.dist([r[3] for r in a[:3]], [r[3] for r in b[:3]])
    rotation = max(math.dist(r[:3], s[:3]) for r, s in zip(a[:3], b[:3]))
    if error > 1e-5 or rotation > 1e-8:
        raise ValueError("saved occurrence transforms disagree")
    return error, rotation


def cross_check(root, parent, key, index, selected, read, root_digest, parent_digest, *, hardware=None):
    labels = []
    path = ""
    owner = root.stem
    for segment in key.split("/"):
        path = f"{path}/{segment}" if path else segment
        row = index[path]
        if row["loaded"] != row["saved_path"] or "@" in segment or "@" in owner:
            raise ValueError("ambiguous assembly ancestry")
        labels.append(f"{segment}@{owner}")
        owner = PureWindowsPath(row["loaded"]).stem
    if owner != parent.stem or "@" in owner or any("@" in k for k in selected):
        raise ValueError("ambiguous assembly owner")
    prefix = "/".join(labels)
    local = {}
    for k in selected:
        ancestor, _, child = k.rpartition("/")
        if ancestor == key:
            label = child+"@"+owner
        elif ancestor in selected and ancestor.rpartition("/")[0] == key:
            component = PureWindowsPath(index[ancestor]["loaded"])
            if component.suffix.lower() != ".sldasm" or "@" in component.stem:
                raise ValueError("invalid saved module assembly")
            label = ancestor.rpartition("/")[2]+"@"+owner+"/"+child+"@"+component.stem
        else:
            raise ValueError("expected a selected parent for each nested interface")
        local[label] = index[k]
    global_rows = {prefix: index[key], **{prefix+"/"+k: v for k, v in local.items()}}
    descriptions = {}
    if hardware:
        keys, path, digest = hardware
        if not keys or any(k not in selected or PureWindowsPath(index[k]["loaded"]) != PureWindowsPath(path)
                           for k in keys):
            raise ValueError("unbound hardware description")
        part_data = read(path, digest)
        try:
            value = _description(part_data)
        except ValueError:
            # Missing properties cannot authorize a different label. Exact repeats remain valid.
            pass
        else:
            descriptions = dict.fromkeys(keys, value)
        del part_data
    world, top = _read(read(root, root_digest), global_rows, owner, prefix+"/", descriptions=descriptions)
    relative, sub = _read(read(parent, parent_digest), local, owner, descriptions=descriptions)
    if top["description_matches"] != sub["description_matches"]:
        raise ValueError("saved component labels disagree")
    for k, frame in world.items():
        if "transform_mm" in index[k]:
            _check_pose(frame, _rigid_matrix(index[k]["transform_mm"]))
    errors = [_check_pose(world[k], matmul(world[key], relative[k])) for k in selected]
    return dict(root_sha256=root_digest, parent_sha256=parent_digest, root=top, parent=sub,
                max_location_error_mm=max(t for t, r in errors), max_rotation_row_error=max(r for t, r in errors),
                transform_mm=world, checked=len(selected), live_verified=False)
