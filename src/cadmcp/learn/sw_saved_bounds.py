"""Offline AABB evidence for the observed SW 17000 Config-0 part layout.

The lightweight stream and model headers are redundant saved metadata.
Use the result for proximity screening only. No solid is read or rebuilt.
"""
import hashlib
import itertools
import math
import struct
import xml.etree.ElementTree as ET

from ..adapters.solidworks.saved_poses import _NAME, _display, _stream
from ..stepped_joint import _rigid_matrix


_NS = "{http://www.solidworks.com/sw2003/schema}"
_PLANE_TAGS = tuple(b"\xff\xfe\xff" + bytes([len(s)]) + s.encode("utf-16le")
                    for s in ("moDefaultRefPlnData_c", "moFaceRefPlnData_c"))


def _read(data, name, budget=2 << 20):
    encoded = bytes((v >> 4) | ((v & 15) << 4) for v in name.encode("ascii"))
    return _stream(data, encoded, budget)


def _check_config(data, name, stamp):
    raw = _read(data, "swXmlContents/Features")
    if b"<!DOCTYPE" in raw or b"\0" in raw:
        raise ValueError("unsupported saved features")
    try:
        root = ET.fromstring(raw.decode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError("invalid saved features") from exc
    if root.tag != _NS+"swSolidWorks" or root.get("swVersion") != "17000":
        raise ValueError("unsupported saved bounds version")

    file, = root.findall(f"{_NS}swHeader/{_NS}swFile")
    configs = root.findall(f"{_NS}swConfigurationList/{_NS}swConfiguration")
    candidates = [c for c in configs if c.get("swMostRecentConfiguration") == "YES"
                  or c.get("swName") == name or c.get("swID") == "0"]
    if len(candidates) != 1:
        raise ValueError("missing or ambiguous saved configuration")
    current = candidates[0]
    if (current.get("swMostRecentConfiguration") != "YES" or not isinstance(name, str) or not name.strip()
            or current.get("swName") != name or current.get("swID") != "0"
            or current.get("swConfigurationNeedsUpdate") != "NO"
            or current.get("swDefeatureConfiguration") != "NO"):
        raise ValueError("unconfirmed saved part configuration")

    models = root.findall(f"{_NS}swModelList/{_NS}swModel")
    model, = [m for m in models if m.get("id") == current.get("swModelRef")
              or m.get("swConfigurationId") == "0" or m.get("swConfigurationName") == name]
    if (file.get("swDocType") != "PART" or not file.get("id") or not file.get("swPath")
            or model.get("swFileRef") != file.get("id") or model.get("swName") != file.get("swPath")
            or not model.get("id") or model.get("id") != current.get("swModelRef")
            or model.get("swConfigurationId") != "0" or model.get("swConfigurationName") != name
            or not stamp or model.get("swLastModifiedStamp") != str(stamp)):
        raise ValueError("unconfirmed part model or modification stamp")


def saved_part_bounds(data: bytes, *, configuration: str, expected_sha256: str,
                      transform_mm=None) -> dict:
    """Read a pinned part snapshot. Raise ValueError for unsupported or conflicting evidence.

    Pass the exact occurrence configuration and optionally a verified rigid 4x4
    part-to-world pose. The world box encloses all eight transformed corners.
    """
    if (not isinstance(data, bytes) or len(data) > 128 << 20 or data[4:8] != b"\0\0\0\4"
            or hashlib.sha256(data).hexdigest() != expected_sha256):
        raise ValueError("unexpected saved part snapshot")
    lw = _read(data, "Contents/Config-0-LWDATA")
    # Check the observed start and end markers even for a CRC-valid stream.
    if (len(lw) < 1381 or not lw.startswith(b"\xff\xff\x01\0\n\0gcXhatch_c", 92)
            or not lw.endswith(_PLANE_TAGS, 0, len(lw)-22)
            or not lw.endswith(struct.pack("<III", 1, 0, 0))):
        raise ValueError("incomplete or unsupported lightweight record")
    stamp, *values = struct.unpack_from("<I10d", lw)
    _check_config(data, configuration, stamp)
    header = _read(data, "Contents/Config-0-ModelHeader")
    part = _read(data, "Contents/Config-0", 32 << 20)
    # The 80 bytes contain center, upper corner, lower corner and radius.
    if (not header.startswith(b"\xff\xff\x01\0\n\0moHeader_c") or header[-160:-80] != lw[4:84]
            or header != _read(data, "Header2") or not part.startswith(b"\xff\xff\x01\0\x08\0moPart_c")
            or part.count(lw[4:84]) != 1):
        raise ValueError("inconsistent saved model headers")

    center, hi, lo, radius = values[:3], values[3:6], values[6:9], values[9]
    if (not all(math.isfinite(v) for v in values)
            or any(not -100 < a < b < 100 or abs((a+b)/2-c) > 1e-10
                   for a, b, c in zip(lo, hi, center))
            or radius <= 0 or abs(radius - math.dist(lo, hi)/2) > 1e-10):
        raise ValueError("invalid or uncentered saved envelope")
    display_hash = None
    if _NAME in data:
        display = _display(data)
        if display[:8] != struct.pack("<II", 1, 1) or display[32:80] != lw[28:76]:
            raise ValueError("saved display and lightweight bounds disagree")
        display_hash = hashlib.sha256(display).hexdigest()

    box = [[v*1000 for v in row] for row in (lo, hi)]
    result = dict(sha256=expected_sha256, configuration=configuration, configuration_id=0,
                  sw_version="17000", modification_stamp=stamp, bounds_local_mm=box,
                  lwdata_sha256=hashlib.sha256(lw).hexdigest(), display_sha256=display_hash,
                  basis="saved_part_headers", live_verified=False, production_release=False)
    if transform_mm is not None:
        if not isinstance(transform_mm, (list, tuple)):
            raise ValueError("expected a 4x4 rigid transform")
        pose = _rigid_matrix(transform_mm)
        corners = [[sum(a*b for a, b in zip(row, (*p, 1))) for row in pose[:3]]
                   for p in itertools.product(*zip(*box))]
        result["bounds_mm"] = [[op(axis) for axis in zip(*corners)] for op in (min, max)]
    return result
