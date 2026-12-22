import math

import pytest
from PIL import Image, ImageDraw

from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import _view_marks, drawing_print_views


def angle(edge="front", direction="up", k=.44, **changes):
    data = dict(name="Gauge", title="定位试件", part_no="G", material="201", material_density_kg_m3=7800,
                category="sheet_metal", base=dict(type="sheet_metal", profile=dict(shape="rect", width=70, height=140),
                                                  thickness=2.5, bend_radius=2.5, k_factor=k,
                                                  flanges=[dict(edge=edge, direction=direction, length=50)]))
    return resolve_part(PartSpec(**{**data, **changes}))


def test_ambiguous_archive_label_needs_an_explicit_density():
    with pytest.raises(CadError, match="explicit material_density"):
        angle(material_density_kg_m3=None)


@pytest.mark.parametrize("k", [.25, .44, .5])
def test_formed_section_and_flat_blank_have_distinct_bend_lengths(k):
    p = angle(k=k, features=[
        dict(feature="hole", type="slot", name="BaseSlots", face="top", size=4.5, slot_length=14,
             slot_angle=90, positions=[[-16.2, 52], [14.8, 52]]),
        dict(feature="hole", type="slot", name="EndSlots", face="front", size=6.5, slot_length=24,
             slot_angle=90, positions=[[-21, 28], [21, 28]]),
        dict(feature="chamfer", name="Corners", edges="sheet_metal_free_corners", size=2)])
    straight = 135 + 45
    cut = 4 * 2 * 2 / 2 + 2 * (14 * 4.5 + 24 * 6.5 + math.pi * (2.25**2 + 3.25**2))
    expected = 2.5 * (70 * (straight + math.pi * 3.75 / 2) - cut)
    assert p.volume_mm3 == pytest.approx(expected)
    assert p.mass_kg == pytest.approx(expected * 7800e-9)
    assert p.flat_pattern == pytest.approx((70, straight + math.pi / 2 * (2.5 + 2.5 * k)))


@pytest.mark.parametrize("edge", ["front", "back", "left", "right"])
@pytest.mark.parametrize("direction", ["up", "down"])
def test_printed_angle_requires_inner_and_outer_legs(edge, direction):
    p = angle(edge, direction)
    plan = plan_part_drawing(DrawingSpec(model="Gauge", sheet="A2", scale=1), p)
    view_name = "left" if edge in ("front", "back") else "front"
    view, = [v for v in drawing_print_views(plan) if v["type"] == view_name]
    assert len(view["section_outline_samples_mm"]) == 12
    # Independent outline in the projected frame. The front bend is on the
    # right in the left view, while the left bend is on the left in the front.
    width, height = view["size_mm"]
    sx = 1 if edge in ("front", "right") else -1
    sy = -1 if direction == "up" else 1
    x, y = sx * width / 2, sy * height / 2
    lines = [((-x, y - sy * t), (x - sx * 5, y - sy * t)) for t in (0, 2.5)]
    lines += [((x - sx * t, -y), (x - sx * t, y - sy * 5)) for t in (0, 2.5)]
    view["origin_on_sheet"] = [80., 80.]

    def verify(segments):
        image = Image.new("L", (480, 480))
        draw = ImageDraw.Draw(image)
        for line in segments:
            draw.line([(240 + u * 3, 240 - v * 3) for u, v in line], fill=255, width=1)
        return _view_marks(image, view, (160., 160.))

    assert verify(lines)["verified_outline_samples"] == 12
    for missing in range(4):
        with pytest.raises(ValueError, match="incomplete printed view"):
            verify(lines[:missing] + lines[missing + 1:])
