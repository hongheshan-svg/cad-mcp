"""Check feature leaders after view pruning, projection, layout and SW compilation."""
from itertools import product

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing
from cadmcp.chamfer_leader import plate_feature_leader
from cadmcp.detailing import VIEW_AXES, plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.step_plate import draft_plate
from test_step_shoulders import sample


def _leaders(tmp_path, **options):
    path = tmp_path/"plate.step"
    path.write_bytes(sample(**options))
    draft = draft_plate(path, name="Review", material="Q235")
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    plan = plan_part_drawing(DrawingSpec.model_validate(draft["drawing"]), part)
    ops = compile_drawing(plan, "Review.SLDPRT")
    assert not plan.missing_views
    return {op.args["ref"]: op.args for op in ops if op.op == "leader_note"}


def test_arm_count_and_real_end_view(tmp_path):
    note = _leaders(tmp_path, arm=True, side=True)["ArmBreak"]
    assert (note["view"], note["text"]) == ("front", "4×C1")
    assert note["at_model"] in set(product((-5.5, 5.5), (.5, 7.5)))


def test_pad_retains_end_projection(tmp_path):
    note = _leaders(tmp_path, raised=True)["EndBreak1"]
    assert (note["view"], note["text"]) == ("left", "3×C1")
    assert note["at_model"] in {(-29.5, .5), (-29.5, 15.5), (-16.5, 15.5)}


def test_ledge_real_shoulder_not_outer_corner(tmp_path):
    note = _leaders(tmp_path, ledge=True, side=True)["EndStep"]
    assert (note["view"], note["text"]) == ("top", "台阶 宽13 深2")
    assert note["at_model"] == (7.5, 8)


@pytest.mark.parametrize("view,center", [("front", 5), ("back", -5), ("left", -3), ("right", 3)])
def test_separate_rim_anchors(view, center):
    spec = PartSpec(name="Disk", part_no="D", title="盘", material="Q235",
                    base=dict(type="extrude", thickness=15, profile=dict(shape="circle", diameter=40, center=(5, 3))),
                    features=[dict(feature="hole", name="Seat", face="top", type="counterbore",
                                   size=5, counterbore=dict(diameter=10, depth=4), positions=[(5, 3)], depth="through"),
                              *[dict(feature="chamfer", name=name, size=c, edges="points", arc_points=[(25, 3, z)])
                                for name, c, z in (("Lower", 1, 0), ("Upper", 2, 15))]])
    part = resolve_part(spec)
    low, high = [plate_feature_leader(part, f, {view, "top"}, VIEW_AXES) for f in part.finishes]
    assert low[:3] == (view, "下端C1", (center+19.5, .5))
    assert high[:3] == (view, "上端C2", (center+19, 14))


def test_box_omitted_edge_is_explicit():
    limits = [(-10, 10), (-20, 20), (0, 6)]
    points = [tuple((a+b)/2 if k == free else (a, b)[s[k]] for k, (a, b) in enumerate(limits))
              for free in range(3) for s in product(range(2), repeat=3) if s[free] == 0]
    points.remove((0, -20, 0))
    part = resolve_part(PartSpec(name="Box", part_no="B", title="块", material="Q235",
                                base=dict(type="extrude", thickness=6, profile=dict(shape="rect", width=20, height=40)),
                                features=[dict(feature="chamfer", name="Break", size=.5, edges="points", points=points)]))
    finish, = part.finishes
    result = plate_feature_leader(part, finish, {"top"}, VIEW_AXES)
    assert result[:2] == ("top", "11×C0.5（除前下棱）")
    assert result[2] in set(product((-9.75, 9.75), (-19.75, 19.75)))
    finish["edge_points"].pop()
    assert plate_feature_leader(part, finish, {"top"}, VIEW_AXES) is None


@pytest.mark.parametrize("fault", ["none", "missing", "duplicate", "wrong_side", "depth", "diameter", "count"])
def test_gateway_holds_incomplete_instructions(tmp_path, monkeypatch, fault):
    from cadmcp.adapters.solidworks import plate_drawing_check as check
    from cadmcp.gateway.service import CadService

    def changed(*args, **kwargs):
        ops = compile_drawing(*args, **kwargs)
        leader, = [o for o in ops if o.op == "leader_note" and o.args["ref"] == "Seats1"]
        diameter, = [o for o in ops if o.op == "through_hole_diameter"]
        if fault == "missing":
            ops.remove(leader)
        if fault == "duplicate":
            ops.append(leader)
        if fault == "wrong_side":
            leader.args["text"] = leader.args["text"].replace("背面", "")
        if fault == "depth":
            leader.args["text"] = leader.args["text"].replace("5.7", "5.75")
        if fault == "diameter":
            diameter.args["diameter"] += .1
        if fault == "count":
            diameter.args["prefix"] = "2×"
        return ops

    monkeypatch.setattr(check, "compile_drawing", changed)
    path = tmp_path/"plate.step"
    path.write_bytes(sample(plate=True, bore=True))
    svc = CadService.from_config(None, workspace_root=str(tmp_path/"work"))
    svc.policy.read_allow.append(tmp_path)
    draft = svc.draft_step_plate(str(path), "Trial", "Q235")
    report = draft["sw_drawing_check"]
    assert not report["native_verified"] and not report["production_release"]
    if fault == "none":
        assert report["status"] == "compiled" and not report["issues"]
        assert [g["method"] for g in report["groups"]] == ["leader_note", "through_hole_diameter"]
    else:
        assert report["status"] == draft["status"] == draft["part"]["properties"]["CADMCP_REVIEW"] == "hold"
        assert len(report["issues"]) == 1


@pytest.mark.parametrize("fault", ["none", "lost_tag", "duplicate_row", "shift", "size", "reverse"])
def test_table_checks_instance_coordinates_and_side(tmp_path, monkeypatch, fault):
    from cadmcp.adapters.solidworks import plate_drawing_check as check

    def changed(plan, *args, **kwargs):
        if fault == "shift":
            plan.hole_table[0]["x"] += .5
        ops = compile_drawing(plan, *args, **kwargs)
        rows, = [o.args["rows"] for o in ops if o.op == "hole_table"]
        tags, = [o.args["tags"] for o in ops if o.op == "hole_tags"]
        if fault == "lost_tag":
            tags.pop(0)
        if fault == "duplicate_row":
            rows.append(rows[0])
        if fault == "size":
            rows[0][3] = "Φ15 通"
        if fault == "reverse":
            rows[0][3] = rows[0][3].replace("（背面）", "")
        return ops

    monkeypatch.setattr(check, "compile_drawing", changed)
    path = tmp_path/"table.step"
    path.write_bytes(sample(plate=True, bore=True))
    draft = draft_plate(path, name="Trial", material="Q235")
    draft["drawing"]["hole_table"] = True
    report = check.check_plate_drawing(draft)
    if fault == "none":
        assert report["status"] == "compiled", report
        assert all(g["method"] == "hole_table" for g in report["groups"])
    else:
        assert report["status"] == "hold" and report["issues"]


@pytest.mark.parametrize("shape", ["arm", "disk"])
def test_section_contour_follows_finished_stock(tmp_path, shape):
    from cadmcp.section import auto_section, geometry

    path = tmp_path/"profile.step"
    path.write_bytes(sample(arm=True, side=True) if shape == "arm" else sample(disk=True))
    draft = draft_plate(path, name="Profile", material="Q235")
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    section = auto_section(part)
    data = geometry(part, section)
    outer, = data["solid"]
    void, = data["voids"]
    if shape == "arm":
        assert section.features == ["ArmStep", "Bores2"]
        assert all(y == 17 for _, y, _ in outer+void)
        assert len(outer) == 8 and max(p[2] for p in outer) == 8
        assert (6, 17, 7) in outer and (5, 17, 8) in outer
        assert sorted({z for _, _, z in void}) == pytest.approx([2.4, 5.6])
    else:
        assert len(outer) == 6 and (9, 0, 10) in outer and (10, 0, 9) in outer


def test_layout_hold_does_not_erase_hole_evidence(tmp_path, monkeypatch):
    from cadmcp.adapters.solidworks import plate_drawing_check as check

    render = check.render

    def clash(plan, part):
        svg, meta = render(plan, part)
        meta["collisions"].append(("left", "leader"))
        return svg, meta

    path = tmp_path/"layout.step"
    path.write_bytes(sample(plate=True, side=True))
    draft = draft_plate(path, name="Check", material="Q235")
    monkeypatch.setattr(check, "render", clash)
    report = check.check_plate_drawing(draft)
    assert report["status"] == "hold" and "layout:collisions" in report["issues"]
    assert report["layout"]["collisions"] >= 1
    assert all(g["matched"] for g in report["groups"])


def test_projection_removes_only_occluded_interval():
    from cadmcp.plate_projection import visible_edges

    far = [(0, 0, 0), (12, 0, 0), (12, 5, 0), (0, 5, 0)]
    near = [(2, -1, 1), (7, -1, 1), (7, 1, 1), (2, 1, 1)]
    for faces in ([near, far], [far[::-1], near[::-1]]):
        edges = set(visible_edges(faces, lambda p: p[:2], (0, 0, 1)))
        assert ((0, 0), (2, 0)) in edges and ((7, 0), (12, 0)) in edges
        assert ((2, 0), (7, 0)) not in edges and ((0, 0), (12, 0)) not in edges
        assert ((0, 5), (12, 5)) in edges


def test_grouped_boss_leader_clears_rotated_ordinate_text():
    from cadmcp.detailing import _seg_box

    pads = [dict(feature="boss", name=f"Pad{i}", face="top", height=2.5,
                 profile=dict(shape="circle", diameter=6.4, center=xy))
            for i, xy in enumerate([(-6.2, -3.5), (6.2, -3.5), (0, 5.8)], 1)]
    holes = [dict(feature="hole", name="Ports", face="top", type="simple", size=2.2, depth="through",
                  positions=[[-17, -8.5], [17, 8.5]]),
             dict(feature="hole", name="Bores", face="top", type="simple", size=8.02, depth="through",
                  diameter_tolerance=dict(upper=0, lower=-.003), positions=list(product([34.6, -34.6], [17.5, -17.5])))]
    part = PartSpec(name="Seat", title="Test", part_no="S", material="AL6061", features=pads+holes,
                    base=dict(type="extrude", profile=dict(shape="rect", width=96, height=52), thickness=11))
    spec = DrawingSpec(model="Seat", sheet="A4", orientation="landscape", part_left_reserve_mm=16,
                       scale=1., sections="none", general_tolerance="",
                       general_geometric_tolerance=None, surface_finish=None,
                       views=[dict(type="front"), dict(type="top")])
    plan = plan_part_drawing(spec, resolve_part(part), frame_left_mm=10)
    label, = [d.extra["label"] for d in plan.dims if (d.extra or {}).get("boss_count") == 3]
    ports, = [d.extra["label"] for d in plan.dims if d.ref == "Ports" and d.kind == "callout"]
    row, = [d for d in plan.dims if d.kind == "ordinate" and d.value == pytest.approx(41.8)]
    x, y = row.extra["sheet_pos"]
    assert label["dir"] == 1 and ports["dir"] == -1
    op, = [op for op in compile_drawing(plan, "Seat.SLDPRT", holes_via="cut")
           if op.op == "through_hole_diameter" and op.args["ref"] == "Ports"]
    assert op.args["position"][0] == pytest.approx((ports["text_at"][0]+ports["elbow"][0])/2)
    for note in (ports, label):
        for end in ("elbow", "end"):
            assert not _seg_box(note["anchor"], note[end], (x-2, y-11, x+2, y+2))


def test_pad_leader_lands_on_rendered_diagonal(tmp_path):
    import math
    from cadmcp.plate_projection import plate_faces, visible_edges

    path = tmp_path/"pad.step"
    path.write_bytes(sample(raised=True))
    draft = draft_plate(path, name="Pad", material="Q235")
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    plan = plan_part_drawing(DrawingSpec.model_validate(draft["drawing"]), part)
    dim, = [d for d in plan.dims if d.ref == "EndBreak1"]
    edges = visible_edges(plate_faces(part), lambda pt: (-pt[1], pt[2]), (-1, 0, 0))
    midpoints = [tuple((x+y)/2 for x, y in zip(a, b)) for a, b in edges
                 if math.isclose(math.dist(a, b), math.sqrt(2))]
    assert dim.at in midpoints and len(midpoints) == 3
