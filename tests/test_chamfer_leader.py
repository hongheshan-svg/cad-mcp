import pytest

from cadmcp.chamfer_leader import rect_chamfer_leader
from cadmcp.detailing import VIEW_AXES, plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def _plate(points, dimensions=(52, 29, 8), *, radius=0, finish="chamfer", size=1, center=(0, 0)):
    width, height, thickness = dimensions
    return resolve_part(PartSpec(
        name="Plate", part_no="Test", title="板", material="AL6061",
        base={"type": "extrude", "thickness": thickness, "profile": {
            "shape": "rect", "width": width, "height": height, "corner_radius": radius, "center": center,
        }},
        features=[{"feature": finish, "name": "Corners", "edges": "points", "size": size, "points": points}],
    ))


def _leader(part, views=("front", "top", "left")):
    return rect_chamfer_leader(part, part.finishes[0], set(views), VIEW_AXES)


def test_aux_post_y_edges_are_separate_in_front_projection():
    part = _plate([(32, 0, 0), (32, 0, 47)], (64, 22, 47))
    assert _leader(part) == ("front", "2×C1", (31.5, 0.5),
                             {"outside_view": True, "alternate_anchors": [(31.5, 46.5)]})
    assert _leader(part, {"back"})[2] == (-31.5, 0.5)
    assert _leader(part, {"top", "left", "iso"}) is None


def test_air_base_vertical_edges_remain_in_top_projection():
    part = _plate([(26, -14.5, 4), (26, 14.5, 4)])
    assert _leader(part) == ("top", "2×C1", (25.5, -14),
                             {"outside_view": True, "alternate_anchors": [(25.5, 14)]})
    assert _leader(part, {"bottom"})[2] == (-25.5, -14)


def test_single_x_edge_offset_stock_and_side_view_mirroring():
    part = _plate([(5, -10.5, 8)], center=(5, 4), size=0.8)
    assert _leader(part) == ("left", "C0.8", (10.1, 7.6),
                             {"outside_view": True, "alternate_anchors": []})
    assert _leader(part, {"right"})[2] == (-10.1, 7.6)


@pytest.mark.parametrize("points", [
    [(26, 0, 0), (26, 14.5, 4)],  # perpendicular edges
    [(26, -1, 0), (26, 1, 0)],    # two picks on the same edge
    [(26, 14.5, 8)],             # ambiguous vertex
    [(26, 0, 4)],                 # face interior
    [(26, -15, 0)],               # outside stock
])
def test_reject_ambiguous_or_inconsistent_edge_groups(points):
    assert _leader(_plate(points)) is None


def test_skip_rounds_and_rounded_profiles():
    assert _leader(_plate([(26, 0, 0)], finish="fillet")) is None
    assert _leader(_plate([(26, 0, 0)], radius=1)) is None


@pytest.mark.parametrize(("dimensions", "points", "view", "anchors"), [
    ((64, 22, 47), [(32, 0, 0), (32, 0, 47)], "front", {(31.5, 0.5), (31.5, 46.5)}),
    ((52, 29, 8), [(26, -14.5, 4), (26, 14.5, 4)], "top", {(25.5, -14), (25.5, 14)}),
])
def test_drawing_keeps_one_counted_leader_on_a_diagonal(dimensions, points, view, anchors):
    part = _plate(points, dimensions)
    plan = plan_part_drawing(DrawingSpec(model=part.name, sheet="A3", scale=1), part)
    dim, = (dim for dim in plan.dims if dim.ref == "Corners")
    assert (dim.view, dim.kind, dim.text) == (view, "callout", "2×C1")
    assert dim.at in anchors
    assert dim.extra["outside_view"]
