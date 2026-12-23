"""Read a bounded subset of saved SW display data, offline, for static review only."""
import re
import struct
import zlib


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
