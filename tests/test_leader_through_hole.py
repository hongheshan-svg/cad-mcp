"""45° 引线沿对角线穿过相邻孔心时也要算作穿孔（中心大孔 + 方形分布小孔）。"""
from cadmcp.detailing import _seg_point_dist, _seg_through, _uv_sheet, plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def test_diagonal_through_box_corners_counts_as_crossing():
    box = (10.0, 10.0, 20.0, 20.0)
    assert _seg_through((0.0, 0.0), (30.0, 30.0), box)
    assert _seg_through((0.0, 30.0), (30.0, 0.0), box)
    assert not _seg_through((0.0, 25.0), (30.0, 25.0), box)


def test_center_bore_leader_avoids_neighbouring_holes():
    part = resolve_part(PartSpec.model_validate({
        "name": "P", "part_no": "1", "title": "气缸安装板", "material": "AL6061-T6",
        "base": {"type": "extrude", "thickness": 12, "profile": {"shape": "rect", "width": 170, "height": 80}},
        "features": [
            {"feature": "hole", "name": "Post", "type": "counterbore", "size": "M8", "positions": [[-65, 0], [65, 0]]},
            {"feature": "hole", "name": "Screw", "type": "simple", "size": 6.6,
             "positions": [[16.25, 16.25], [-16.25, 16.25], [-16.25, -16.25], [16.25, -16.25]]},
            {"feature": "hole", "name": "Pilot", "type": "simple", "size": 30, "tolerance": "H11",
             "positions": [[0, 0]]}]}))
    plan = plan_part_drawing(DrawingSpec(model="P"), part)
    note, = [d for d in plan.dims if d.kind == "callout" and d.ref == "Pilot"]
    view, = [v for v in plan.views if v.type == note.view]
    label = note.extra["label"]
    holes = next(h for h in part.holes if h.name == "Screw").instances
    for inst in holes:
        center = _uv_sheet(view, part.bbox, (inst.xyz[0], inst.xyz[1]))
        assert _seg_point_dist(center, label["anchor"], label["elbow"]) > 3.3 * view.scale, center
