import asyncio
import hashlib
import math

import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.rules import check_part


def member():
    return PartSpec(name="Tube", part_no="T1", title="Tube", material="Q235", tube_stock=True,
                    base=dict(type="extrude", thickness=300,
                              profile=dict(shape="rect", width=60, height=40, corner_radius=6)),
                    features=[
                        dict(feature="pocket", name="Void", depth="through",
                             profile=dict(shape="rect", width=52, height=32, corner_radius=2)),
                        dict(feature="hole", type="simple", name="A", face="back", size=8,
                             depth=4.5, positions=[[6, 75]]),
                        dict(feature="hole", type="simple", name="B", face="front", size=8,
                             depth=4.5, positions=[[6, 75]]),
                        dict(feature="hole", type="simple", name="C", face="left", size=5,
                             depth=4.5, positions=[[-4, 110]])])


def test_near_wall_volume_and_drawing():
    spec = member()
    part = resolve_part(spec)
    expected = (60*40-52*32-(4-math.pi)*(36-4))*300-math.pi*(8**2*2+5**2)
    assert part.volume_mm3 == pytest.approx(expected)
    spec.features[1].depth = 7
    assert resolve_part(spec).volume_mm3 == pytest.approx(expected)
    assert not any(r["rule"] == "R011" for r in check_part(part))
    plan = plan_part_drawing(DrawingSpec(model="Tube", sections="none"), part)
    for h in part.holes:
        assert "仅穿近壁" in h.callout and "↧" not in h.callout
        assert any(d.ref == h.name and d.view == h.face and d.text == h.callout for d in plan.dims)
    with pytest.raises(CadError, match="entry view"):
        plan_part_drawing(DrawingSpec(model="Tube", views=[dict(type="front"), dict(type="top")]), part)
    spec.tube_stock = False
    assert any(r["rule"] == "R011" for r in check_part(resolve_part(spec)))


@pytest.mark.parametrize("depth", [4, 36, 38, "through"])
def test_depth(depth):
    spec = member()
    spec.features[1].depth = depth
    with pytest.raises(CadError):
        resolve_part(spec)


@pytest.mark.parametrize("problem", ["radius", "wall", "bend", "overlap", "edge", "chamfer"])
def test_invalid_stock(problem):
    spec = member()
    inner = spec.features[0].profile
    if problem == "radius":
        inner.corner_radius = 3
    elif problem == "wall":
        inner.width = 54
    elif problem == "bend":
        spec.features[1].positions = [(21, 75)]
    elif problem == "overlap":
        spec.features[1].positions = [(0, 75), (7, 75)]
    elif problem == "edge":
        spec.features[1].positions = [(0, 3)]
    else:
        spec.features[1].chamfer = .5
    with pytest.raises(CadError):
        resolve_part(spec)
