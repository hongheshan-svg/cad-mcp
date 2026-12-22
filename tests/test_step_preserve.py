"""Direct-edge STEP sources keep the local frame, units and uncertainty of the original."""
import base64

import pytest

pytest.importorskip("OCP")
from cadmcp.feed_index import _scene
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted, _write_step
from cadmcp.learn.step_preserve import _records
from cadmcp.learn.step_shoulders import _parse


def direct_edges(shape):
    blob = _write_step(shape)
    rows, _ = _parse(blob)
    records = _records(blob)
    for key, (kind, refs, _) in rows.items():
        if kind == b"EDGE_CURVE":
            curve = refs[-1]
            assert rows[curve][0] == b"SURFACE_CURVE"
            records[key] = records[key].replace(b"#%d," % curve, b"#%d," % rows[curve][1][0])
    return (blob.partition(b"DATA;")[0]+b"DATA;\n"+b";\n".join(records.values())+
            b";\nENDSEC;\nEND-ISO-10303-21;\n")


def test_preserved_placement_and_only_shape_records():
    original = _box(0, 3, 2, 6, 3, 10)
    position = _mounted(original, translate(10, -1, 5)[:3], copy=False)
    parts = dict(one=position, two=_box(0, 3, 2, 6, 8, 11))
    source = direct_edges(original).replace(b"EDGE_CURVE('',", b"EDGE_CURVE('private #42',")
    packet = _scene(parts, preserve_first=source)
    assert packet["solid_count"] == 2 and packet["readback"]
    assert packet["bounds_mm"]["one"][0] == pytest.approx([10, 1, 8])
    assert b"private" not in base64.b64decode(packet["step_base64"])
    with pytest.raises(ValueError):
        _scene(parts, preserve_first=direct_edges(_box(0, 3, 2, 6, 4, 11)))
    with pytest.raises(ValueError, match="AP214"):
        _scene(parts, preserve_first=source.replace(b"AUTOMOTIVE_DESIGN", b"OTHER"))
    with pytest.raises(ValueError, match="millimetre"):
        _scene(parts, preserve_first=source.replace(b".MILLI.,.METRE.", b".CENTI.,.METRE."))
