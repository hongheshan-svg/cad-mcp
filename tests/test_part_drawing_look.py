"""零件图样式：视图居中、投影视图同比例、坐标尺寸排成一行且从最近的孔引出。"""
import re

import pytest

from cadmcp.detailing import plan_part_drawing
from cadmcp.detailing.base import _view_box
from cadmcp.detailing.geometry import ORD_GAP, ORD_H
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import render

PLATE = dict(name="BR", part_no="BR-01", title="支架", material="Q235",
             base=dict(type="extrude", thickness=15, profile=dict(shape="rect", width=160, height=100)),
             features=[dict(feature="hole", name="Dowel", type="simple", size=8, tolerance="H7", positions=[[-65, 0], [65, 0]]),
                       dict(feature="hole", name="Fix", type="counterbore", size="M8",
                            positions=[[-65, -35], [65, -35], [-65, 35], [65, 35]]),
                       dict(feature="hole", name="Bore", type="simple", size=25, tolerance="H7", positions=[[0, 0]])])
SHAFT = dict(name="SH", part_no="SH-01", title="轴", material="45#", base=dict(type="shaft", steps=[
    dict(length=30, diameter=20, tolerance="k6"), dict(length=60, diameter=28), dict(length=35, diameter=16, tolerance="h7")]))
SLEEVE = dict(name="SL", part_no="SL-01", title="套", material="45#", base=dict(
    type="shaft", steps=[dict(length=60, diameter=50)], bores=[dict(diameter=30)]))


def _plan(spec, **drawing):
    part = resolve_part(PartSpec.model_validate(spec))
    return plan_part_drawing(DrawingSpec(model=spec["name"], **drawing), part), part


def test_shaft_view_is_centred_between_the_frame_lines():
    plan, _ = _plan(SHAFT, sheet="A3")
    x0, _, x1, _ = _view_box(plan.views[0])
    assert (x0 + x1) / 2 == pytest.approx(plan.sheet_size[0] / 2, abs=5)


def test_projected_views_stay_aligned_and_equal_in_scale():
    plan, _ = _plan(PLATE)
    front, top = (next(v for v in plan.views if v.type == kind) for kind in ("front", "top"))
    assert front.scale == top.scale
    assert front.origin_on_sheet[0] == pytest.approx(top.origin_on_sheet[0], abs=.01)


def test_ordinates_share_one_row_and_start_at_the_nearest_hole():
    plan, part = _plan(PLATE)
    svg, _ = render(plan, part)
    ordinates = [d for d in plan.dims if d.kind == "ordinate" and d.view == "top"]
    assert next(d for d in ordinates if d.axis == "y" and d.value == 85).at == pytest.approx((65, 35))
    assert next(d for d in ordinates if d.axis == "x" and d.value == 15).at == pytest.approx((-65, -35))
    for axis, k in (("x", 0), ("y", 1)):
        along = sorted(d.extra["sheet_pos"][k] for d in ordinates if d.axis == axis)
        assert all(b - a >= ORD_GAP - .02 for a, b in zip(along, along[1:]))
    # 50 紧挨剖切符号，整串一起外移，数字左端仍在一条线上
    texts = {m[2]: m[1] for m in re.finditer(r"<text x='([\d.]+)'[^>]*font-size='" + f"{ORD_H:g}" + r"'[^>]*>(\d+)</text>", svg)}
    assert len({texts[value] for value in ("85", "50")}) == 1


@pytest.mark.parametrize(("spec", "views"), [
    (PLATE, [{"type": "front"}, {"type": "top", "scale": .5}]),
    (SLEEVE, [{"type": "front"}, {"type": "left", "scale": .5}]),
])
def test_a_projected_view_cannot_have_its_own_scale(spec, views):
    with pytest.raises(CadError, match="比例必须相同"):
        _plan(spec, views=views, scale=1, sections="none")
