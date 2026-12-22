"""Synthetic raw deflate records, independent of CAD software and local archives."""
import hashlib
import math
import struct
import zlib

import pytest

from cadmcp.learn.sw_saved_bounds import saved_part_bounds


FEATURES = b"""<swSolidWorks xmlns="http://www.solidworks.com/sw2003/schema" swVersion="17000">
<swHeader><swFile id="3" swDocType="PART" swPath="part.sldprt"/></swHeader>
<swModelList><swModel id="2" swName="part.sldprt" swFileRef="3" swConfigurationName="A"
 swConfigurationId="0" swLastModifiedStamp="58"/></swModelList>
<swConfigurationList><swConfiguration swID="0" swName="A" swModelRef="2"
 swMostRecentConfiguration="YES" swConfigurationNeedsUpdate="NO" swDefeatureConfiguration="NO"/>
</swConfigurationList></swSolidWorks>"""
BOX = (0.001, 0.002, 0.003, 0.003, 0.005, 0.007, -0.001, -0.001, -0.001,
       math.hypot(0.002, 0.003, 0.004))
LW = "Contents/Config-0-LWDATA"
DISPLAY = "Contents/DisplayLists"


def _streams(values=BOX):
    bounds = struct.pack("<10d", *values)
    header = b"\xff\xff\x01\0\n\0moHeader_c" + bounds + bytes(80)
    lw = struct.pack("<I", 58) + bounds + bytes(8) + b"\xff\xff\x01\0\n\0gcXhatch_c"
    tag = b"\xff\xfe\xff\x15" + "moDefaultRefPlnData_c".encode("utf-16le")
    lw = lw.ljust(1315, b"\0") + tag + bytes(10) + struct.pack("<III", 1, 0, 0)
    return {"swXmlContents/Features": FEATURES, LW: lw,
            "Contents/Config-0": b"\xff\xff\x01\0\x08\0moPart_c" + bounds,
            "Contents/Config-0-ModelHeader": header, "Header2": header}


def _record(name, raw):
    packed = zlib.compress(raw, wbits=-15)
    return (struct.pack("<HHHIIIIHH", 20, 6, 8, 0, zlib.crc32(raw), len(packed), len(raw), len(name), 0)
            + bytes((x >> 4) | ((x & 15) << 4) for x in name.encode()) + packed)


def _part(streams):
    return b"test\0\0\0\4" + b"".join(_record(k, v) for k, v in streams.items())


def _read(data, config="A", **kwargs):
    return saved_part_bounds(data, configuration=config, expected_sha256=hashlib.sha256(data).hexdigest(),
                             **kwargs)


def test_saved_box_and_transformed_corners():
    v = math.sqrt(0.5)
    pose = [[v, -v, 0, 10], [v, v, 0, -6], [0, 0, 1, 8], [0, 0, 0, 1]]
    result = _read(_part(_streams()), transform_mm=pose)
    assert result["bounds_local_mm"] == [[-1, -1, -1], [3, 5, 7]]
    assert result["bounds_mm"][0] == pytest.approx([10-6*v, -6-2*v, 7])
    assert result["bounds_mm"][1] == pytest.approx([10+4*v, -6+8*v, 15])
    assert result["modification_stamp"] == 58
    assert result["display_sha256"] is None
    assert not result["live_verified"] and not result["production_release"]


def test_reject_snapshot_config_pose_or_stream_mismatch():
    data = _part(_streams())
    with pytest.raises(ValueError):
        saved_part_bounds(data, configuration="A", expected_sha256="0"*64)
    with pytest.raises(ValueError):
        _read(data, "a")
    with pytest.raises(ValueError):
        _read(data, transform_mm=[[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    for altered in [data[:-3], data + _record(LW, _streams()[LW]), data[:-1]+bytes([data[-1] ^ 255])]:
        with pytest.raises(ValueError):
            _read(altered)


@pytest.mark.parametrize("key", list(_streams()))
def test_each_record_required_and_cross_checked(key):
    streams = _streams()
    raw = streams.pop(key)
    with pytest.raises(ValueError):
        _read(_part(streams))
    streams[key] = raw[:32] + bytes([raw[32] ^ 1]) + raw[33:]
    with pytest.raises(ValueError):
        _read(_part(streams))


@pytest.mark.parametrize("old,new", [
    (b"17000", b"18000"), (b"PART", b"ASSEMBLY"), (b'="58"', b'="59"'),
    (b'NeedsUpdate="NO"', b'NeedsUpdate="YES"'), (b'="YES"', b'="NO"'),
    (b'swID="0"', b'swID="1"'), (b'ModelRef="2"', b'ModelRef="4"'),
    (b'FileRef="3"', b'FileRef="4"'), (b'ConfigurationName="A"', b'ConfigurationName="B"'),
    (b"</swConfigurationList>", b'<swConfiguration swID="0" swName="B"/></swConfigurationList>'),
    (b"<swSolidWorks ", b"<!DOCTYPE swSolidWorks><swSolidWorks "),
])
def test_unconfirmed_version_or_configuration(old, new):
    streams = _streams()
    streams["swXmlContents/Features"] = FEATURES.replace(old, new)
    with pytest.raises(ValueError):
        _read(_part(streams))


@pytest.mark.parametrize("index,value", [(0, 0), (3, math.inf), (5, math.nan), (8, 2), (9, 0)])
def test_invalid_box_even_with_identical_repeats(index, value):
    values = list(BOX)
    values[index] = value
    with pytest.raises(ValueError):
        _read(_part(_streams(values)))


def test_present_display_must_agree():
    display = struct.pack("<II9d", 1, 1, *BOX[:9])
    result = _read(_part(_streams() | {DISPLAY: display}))
    assert result["display_sha256"] == hashlib.sha256(display).hexdigest()
    assert "bounds_mm" not in result
    for bad in [display[:-2], display[:32] + bytes(48), b"invalid"]:
        with pytest.raises(ValueError):
            _read(_part(_streams() | {DISPLAY: bad}))


def test_incomplete_record_even_with_recomputed_crc():
    streams = _streams()
    with pytest.raises(ValueError):
        _read(_part(streams | {LW: streams[LW][:-1]}))
