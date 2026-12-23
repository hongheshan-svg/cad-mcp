"""Generated, non-project fixtures for the supported SW display record layout."""
import struct
import zlib

import pytest

from cadmcp.adapters.solidworks.saved_poses import _display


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
