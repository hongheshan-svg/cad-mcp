"""Bounded paired vertex and normal blocks from a saved part display cache."""
import math
import re
import struct

from .saved_poses import _display

_BLOCK = struct.pack("<III", 12, 100, 2)


def saved_face_samples(data):
    """Return local mm coordinates, with no claim of topology or configuration."""
    raw = _display(data)
    cursor = count = total = 0
    faces = []
    for match in re.finditer(re.escape(_BLOCK), raw):
        start = match.start()
        count += 1
        if count > 2048 or start < cursor or start+16 > len(raw):
            raise ValueError("invalid saved face block")
        n = struct.unpack_from("<I", raw, start+12)[0]
        end = start+16+12*n
        if n > 8192 or end > len(raw):
            raise ValueError("oversized or incomplete saved face")
        cursor = end
        if count % 2:
            positions = start
            continue
        if start != positions+16+12*n or raw[positions:positions+16] != raw[start:start+16]:
            raise ValueError("unmatched display positions and normals")
        if n == 0:
            continue
        total += n
        if len(faces) >= 256 or n < 3 or total > 100_000:
            raise ValueError("unsupported saved face count or size")
        pts = [tuple(1000*x for x in pt) for pt in struct.iter_unpack("<fff", raw[positions+16:start])]
        normals = list(struct.iter_unpack("<fff", raw[start+16:end]))
        if (any(not math.isfinite(x) or abs(x) > 1e6 for pt in pts for x in pt)
                or any(not abs(math.hypot(*normal)-1) < 1e-5 for normal in normals)):
            raise ValueError("invalid display point or normal")
        faces.append((pts, normals))
    if count % 2 or not faces:
        raise ValueError("unsupported display sample set")
    return faces
