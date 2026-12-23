import base64
import hashlib
import math

import pytest

from cadmcp.detailing import parameter_notes
from cadmcp.gateway import server
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import _open_slot_rim
from test_adjuster_relief import invoke, site


@pytest.mark.parametrize("angle,center,length,face,depth,cut", [
    (90, [0, 25.75], 22.5, "top", 2, 12*9.5+18*math.pi),
    (180, [-13.75, 0], 22.5, "bottom", 2, 12*9.5+18*math.pi),
    (0, [2, 0], 60, "top", "through", 40*12),
    (90, [0, 22], 22, "top", 2, 120+36*math.pi-(12*math.pi-3*math.sqrt(27))),
])
def test_cut_volume_excludes_tool_overrun(angle, center, length, face, depth, cut):
    spec = PartSpec(name="Plate", material="Q235", title="Plate", part_no="TEST",
                    base=dict(type="extrude", thickness=5,
                              profile=dict(shape="rect", width=40, height=50, center=[2, 5])),
                    features=[dict(feature="pocket", name="Slot", face=face, depth=depth,
                                   profile=dict(shape="slot", width=12, length=length,
                                                angle=angle, center=center))])
    part = resolve_part(spec)
    assert part.volume_mm3 == pytest.approx(10000-cut*(5 if depth == "through" else depth))
    rim = _open_slot_rim(part, part.pockets[0])
    if center[1] == 25.75:
        assert rim[0] == (-6, 30) and rim[-1] == (6, 30)
        assert min(y for x, y in rim) == pytest.approx(14.5)
    else:
        assert rim is None
