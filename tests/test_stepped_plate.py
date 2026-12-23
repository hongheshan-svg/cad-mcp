import base64
import math

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.stepped_plate import export_stepped_plate
from cadmcp.render_svg import _plate_outline, _shoulder_spans
from test_adjuster_relief import invoke, site


@pytest.fixture
def rear(site, tmp_path):
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape
    from test_module_board import _write

    s = _box(-40, 40, -90, 0, 0, 15)
    for tool in [_box(-20, 20, -91, -45, -1, 16), _box(-41, 41, -91, -55, 12, 16),
                 _cylinder((30, -75, 0), (0, 0, 1), 2.1, -1, 16),
                 _cylinder((-31, -25, 0), (0, 0, 1), 2.1, -1, 16)]:
        s = _cut_shape(s, tool)
    site["board"] = _write(tmp_path/"rear.step", s)
    return dict(relief=site, stock_kind="stepped_polygon", title="试验板", project="Trial",
                part_no="TEST-01", material="Q235A", material_density_kg_m3=7850,
                surface_treatment="待定", threads=[dict(size="M5", basis="drawing", centers_mm=[[30, -75]])])


def test_concave_rounds_local_stock_and_slot_have_analytic_volume():
    pytest.importorskip("OCP")
    from cadmcp.learn.plate_bore_map import plate_bore_map

    points = [(-40, -45), (-20, -45), (-20, 0), (20, 0), (20, -45), (40, -45), (40, 45), (-40, 45)]
    spec = PartSpec(name="Plate", part_no="TEST-02", title="Fork", material="Q235",
                    base=dict(type="extrude", thickness=15, profile=dict(shape="polygon", points=points)),
                    features=[dict(feature="pocket", name="Step", face="bottom", depth=3,
                                   profile=dict(shape="rect", width=82, height=36, center=[0, -28])),
                              dict(feature="hole", type="slot", name="Adjust", size=5, slot_length=8,
                                   slot_angle=90, positions=[[-30, -30]]),
                              dict(feature="fillet", name="Corner", size=3, edges="points",
                                   points=[[-40, -45, 9], [-20, 0, 7.5]])])
    part = resolve_part(spec)
    r = export_stepped_plate(part)
    delta = 9*(1-math.pi/4)
    assert r["volume_mm3"] == pytest.approx((80*90-40*45)*15-(40*35-delta)*3-12*(40+6.25*math.pi))
    assert len(_plate_outline(part)) > len(points)
    raw = base64.b64decode(r["step_base64"])
    slot, = plate_bore_map(raw)["slots"]
    assert slot["span_mm"] == pytest.approx((3, 15))
    assert slot["angle_deg"] == pytest.approx(90)
    spec.features[-1].points[0] = (-40, -45, 7.5)
    with pytest.raises(ValueError):
        export_stepped_plate(resolve_part(spec))
