import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ir.window_relief import window_relief_delta


def sample():
    def cut(name, x, width, depth):
        return dict(name=name, feature="pocket", face="bottom", depth=depth,
                    profile=dict(shape="rect", center=[x, 0], width=width, height=40))

    part = PartSpec(name="Window", title="Plate", part_no="W1", material="AL6061", material_density_kg_m3=2700,
                    base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=60, height=40)),
                    features=[cut("Left", -15, 30, 3), cut("Right", 15, 30, 1),
                              dict(feature="pocket", name="Opening", face="top", depth="through",
                                   profile=dict(shape="rect", width=20, height=10)),
                              dict(feature="hole", name="Pilot", face="top", type="simple",
                                   size=4, depth="through", positions=[[-20, 0]])])
    return resolve_part(part)


def test_disjoint_bottom_steps_use_local_window_and_pilot_depths():
    part = sample()
    volume = (30*40-10*10)*(7+9)-math.pi*4*7
    assert part.volume_mm3 == pytest.approx(volume)
    assert part.mass_kg == pytest.approx(volume*2.7e-6)
    corners = [dict(edges="points", type="fillet", edge_points=[(-10, 5, 6), (10, 5, 6)], size=2),
               dict(edges="points", type="chamfer", edge_points=[(30, 20, 6)], size=1)]
    delta = window_relief_delta(part.profile, 10, part.pockets, corners)
    assert delta == pytest.approx(400+(4-math.pi)*16-4.5)


def test_refuse_double_bottom_cut_or_ambiguous_finish():
    part = sample()
    assert window_relief_delta(part.profile, 10, part.pockets+part.pockets[:1], []) is None
    for pt in [(-10, 5, 1), (0, 5, 6)]:
        corner = dict(edges="points", type="fillet", edge_points=[pt], size=2)
        assert window_relief_delta(part.profile, 10, part.pockets, [corner]) is None
