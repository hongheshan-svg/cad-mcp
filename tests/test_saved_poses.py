"""Generated, non-project fixtures for the supported SW display record layout."""
from pathlib import Path
import struct
import zlib

import pytest

from cadmcp.adapters.solidworks.saved_poses import _display, _read, cross_check
from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import invert_rigid, matmul, rotate_xyz, translate
from test_row_registration import setup_rows  # noqa: F401


def _label(value):
    data = value.encode("utf-16le")
    n = len(data)//2
    size = bytes([n]) if n < 255 else b"\xff"+struct.pack("<H", n)
    return b"\xff\xfe\xff"+size+data


def _pose(label, file, matrix, config="A", alias=None, *, short=False):
    head = _label(label)+bytes([not short])
    if not short:
        head += struct.pack("<9d", *(matrix[i][j] for j in range(3) for i in range(3)))
    head += struct.pack("<4d", *(r[3]/1000 for r in matrix[:3]), 1)
    stem = _label(file.stem)
    return head+bytes(83)+_label(alias or config)+bytes(12)+stem+_label(file.name)+bytes(68)+stem+_label(config)


def _archive(data, *, bad_crc=False, extra=b"", stream=b"Contents/DisplayLists"):
    compressed = zlib.compress(data)[2:-4]+extra
    name = bytes((v%16)*16+v//16 for v in stream)
    return (struct.pack("<HHHIIIIHH", 20, 6, 8, 0, zlib.crc32(data)^bad_crc, len(compressed),
                        len(data), len(name), 0)+name+compressed)


def test_display_stream_integrity_and_limits():
    valid = _archive(b"ok")
    assert _display(valid) == b"ok"
    for data in [valid+valid, valid[:-1], _archive(b"ok", bad_crc=True), _archive(b"ok", extra=b"oops"),
                 valid[:18]+struct.pack("<I", 1 << 30)+valid[22:], b"not an assembly"]:
        with pytest.raises(ValueError):
            _display(data)


def test_saved_description_requires_matching_part_and_both_assembly_records(tmp_path):
    root, parent, part = [tmp_path/f for f in ("M.SLDASM", "U.SLDASM", "Bolt.SLDPRT")]
    frame = translate(0, 0, 0)
    index = {key: dict(instance=key, loaded=str(file), saved_path=str(file), configuration="A")
             for key, file in [("U-1", parent), ("U-1/Bolt-1", part)]}
    top = _pose("U-1@M", parent, frame)
    name = "Bolt-1@U"
    description = "BOLT-P4"

    def role(label):
        before, _, after = _pose(label, part, frame).rpartition(_label(part.stem))
        return before+_label(description)+after

    xml = b"""<Properties xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
    <propertySection name="UserDefinedProperties"><property name="Description" IsEquation="False">
    <vt:lpstr>BOLT-P4</vt:lpstr><FPVals><vt:lpstr>BOLT-P4</vt:lpstr></FPVals></property>
    </propertySection></Properties>"""
    data = {root: _archive(top+role("U-1@M/"+name)), parent: _archive(role(name))}
    selected = ["U-1/Bolt-1"]

    def check():
        return cross_check(root, parent, "U-1", index, selected, lambda path, _: data[path], "r", "p",
                           hardware=(selected, part, "h"))

    stream = b"docProps/custom.xml"
    for bad in (xml.replace(b"BOLT-P4", b"X", 1), xml.replace(b"False", b"True"), xml.replace(b"P4", b"P5")):
        data[part] = _archive(bad, stream=stream)
        with pytest.raises(ValueError):
            check()
    data[part] = _archive(xml, stream=stream)
    assert check()["root"]["description_matches"] == selected
    data[parent] = _archive(_pose(name, part, frame))
    with pytest.raises(ValueError, match="labels disagree"):
        check()


def test_qualified_labels_and_configuration():
    key = "机"*255+"-1@Parent"
    file = Path("工件.SLDPRT")
    expected = {key: dict(instance="piece", loaded=str(file), configuration="A")}
    frame = translate(4, 6, 17)
    record = _pose(key, file, frame, short=True)
    frames, meta = _read(_archive(record), expected, "Parent")
    assert frames["piece"] == frame and meta["flexible"] == []
    frame[2][2] = -1
    for bad in [record+record, record[:-1], _pose(key, file, frame), _pose(key, file, translate(0, 0, 0), "B"),
                _pose(key, file, translate(0, 0, 0), alias="B-_flexible1"),
                record+_pose("other@Parent", file, translate(0, 0, 0))]:
        with pytest.raises(ValueError):
            _read(_archive(bad), expected, "Parent")


def test_dual_archive_gateway_rejects_conflicting_snapshot_or_parent(setup_rows):
    root, rows, reg, plan = setup_rows
    model, parent = root/"Sample.SLDASM", root/"Unit.SLDASM"
    key = "单元-2"
    location = matmul(translate(57, 23, -11), rotate_xyz(0, 0, 90))
    label = key+"@Sample"
    world = _pose(label, parent, location, alias="A-_flexible1")
    local = b""
    for row in rows:
        file = Path(row["loaded"])
        name = row["instance"]+"@Unit"
        row["instance"] = key+"/"+row["instance"]
        m = row.pop("transform_mm")
        world += _pose(label+"/"+name, file, m)
        local += _pose(name, file, matmul(invert_rigid(location), m))
    rows.append(dict(instance=key, loaded=str(parent), saved_path=str(parent), configuration="A", suppressed=False))
    model.write_bytes(_archive(world))
    parent.write_bytes(_archive(local))
    reg["saved_parent_sha256"] = _sha256(parent)
    result = plan(parent=key)
    assert result["saved_poses"]["checked"] == 7 and result["saved_poses"]["root"]["flexible"] == [key]
    assert result["gauge"]["job"] and not result["saved_poses"]["live_verified"]
    rows[0]["transform_mm"] = location
    assert plan(parent=key)["error"]["code"] == "SPEC_INVALID"
    rows[0].pop("transform_mm")
    replacement = local.replace(struct.pack("<d", .044), struct.pack("<d", .04425), 1)
    assert replacement != local
    parent.write_bytes(_archive(replacement))
    assert plan(parent=key)["error"]["code"] == "CHECKS_NOT_PASSED"
    reg["saved_parent_sha256"] = _sha256(parent)
    assert "disagree" in plan(parent=key)["error"]["message"]
    parent.write_bytes(_archive(local))
    reg["saved_parent_sha256"] = _sha256(parent)
    rows.pop(1)
    assert "additional" in plan(parent=key)["error"]["message"]


def test_saved_nested_feet_are_qualified_by_module_and_compared_in_world_frame(tmp_path):
    root, parent = tmp_path/"Machine.SLDASM", tmp_path/"Unit.SLDASM"
    mod, foot = tmp_path/"Group.SLDASM", tmp_path/"Foot.SLDPRT"
    prefix = "Unit-1@Machine"
    basis = matmul(translate(300, 25, 0), rotate_xyz(0, 0, 90))
    top = _pose(prefix, parent, basis)
    local = b""
    rows = {"Unit-1": dict(instance="Unit-1", loaded=str(parent), saved_path=str(parent), configuration="A")}
    for i in (1, 2):
        group = f"Group-{i}"
        for child, label, file, z in [("", "", mod, 0), ("/Foot-1", "/Foot-1@Group", foot, 8)]:
            key = f"Unit-1/{group}"+child
            name = group+"@Unit"+label
            rows[key] = dict(instance=key, loaded=str(file), saved_path=str(file), configuration="A")
            frame = translate(80*i, 0, z)
            top += _pose(prefix+"/"+name, file, matmul(basis, frame))
            local += _pose(name, file, frame)
    archives = {root: _archive(top), parent: _archive(local)}

    def check():
        return cross_check(root, parent, "Unit-1", rows, list(rows)[1:], lambda path, _: archives[path], "a", "b")

    result = check()
    assert result["checked"] == 4 and result["max_location_error_mm"] < 1e-8
    archives[parent] = _archive(local+_pose("Group-1@Unit/Extra@Group", foot, translate(0, 0, 0)))
    with pytest.raises(ValueError, match="additional"):
        check()
    archives[parent] = _archive(local.replace(struct.pack("<d", .008), struct.pack("<d", .009), 1))
    with pytest.raises(ValueError, match="disagree"):
        check()
