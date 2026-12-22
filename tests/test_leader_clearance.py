from types import SimpleNamespace

import pytest

from cadmcp.detailing import _seg_point_dist, plan_part_drawing
from cadmcp.drawing_review import pending_native_drawings
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.leader_clearance import _boss_text, _dimension, _shoulder, leader_targets


def test_ordinate_plate_keeps_individual_supports_and_routes_around_rims():
    pads = [dict(feature="boss", name=f"Foot{i}", face="top", height=3,
                 profile=dict(shape="circle", diameter=4.5, center=center))
            for i, center in enumerate(((-5.4, -33), (5.4, -33), (0, 38)))]
    holes = [dict(feature="hole", name="Free", face="top", type="simple", size=9, depth="through",
                  positions=[[0, -18], [0, 18]]),
             dict(feature="hole", name="Seats", face="top", type="counterbore", size=4.5, depth="through",
                  counterbore=dict(diameter=8, depth=4.5), positions=[[-12, 0], [12, 0]])]
    part = PartSpec(name="Tray", part_no="Plate", title="Tray", material="AL6061",
                    base=dict(type="extrude", profile=dict(shape="rect", width=46, height=84), thickness=7),
                    features=pads+holes)
    spec = DrawingSpec(model="Tray", sheet="A3", views=[dict(type="front"), dict(type="top")],
                       sections="none", scale=2)
    plan = plan_part_drawing(spec, resolve_part(part), frame_left_mm=25)
    targets = leader_targets(plan)
    assert [t["ref"] for t in targets] == ["Foot0", "Foot1", "Foot2", "Free"]
    upper = targets[2]
    assert upper["at"][1] > upper["view_box"][3]+6
    label = next(d.extra["label"] for d in plan.dims if d.ref == "Free" and d.kind == "callout")
    for p in [label["elbow"], (label["end"][0]+3, label["end"][1])]:
        assert _seg_point_dist(upper["center"], label["anchor"], p) > upper["radius"]+2


def test_dimension_requires_printed_line_and_leaders():
    dim = SimpleNamespace(ref="overall_z", extra={"sheet_pts": [(50, 10), (50, 90)],
                                                "sheet_pos": (30, 50), "orient": "v"})
    plan = SimpleNamespace(balloons=[{}], dims=[dim])
    target, = leader_targets(plan)
    line = [((30.02, 90), (30.02, 10))]
    rows = [dict(item="6", radial_stroke_mm=((25, 20), (48, 60)))]
    assert _dimension(target, line, rows)["items"] == ["6"]
    assert _dimension(target, [], rows)["status"] == "unmeasured"
    assert _dimension(target, line, [{}])["status"] == "unmeasured"
    rows[0]["radial_stroke_mm"] = ((32, 20), (48, 60))
    assert _dimension(target, line, rows)["status"] == "clear"


def test_boss_text_crossing_and_ambiguity():
    target = dict(text="高3", at=(100, 52), view_box=(70, 10, 120, 50))
    glyphs = [("高", (101, 49, 104, 52), 1), ("3", (105, 49, 107, 52), 1)]
    lines = [((120, 50), (70, 50))]
    assert _boss_text(target, glyphs, lines)["status"] == "conflict"
    assert _boss_text(target, glyphs+glyphs, lines)["status"] == "unmeasured"
    assert _boss_text(target, glyphs, [])["status"] == "unmeasured"
    assert _boss_text(target, glyphs, [((70, 10), (120, 10))])["status"] == "unmeasured"
    raised = [(a, (b[0], 52, b[2], 55), i) for a, b, i in glyphs]
    assert _boss_text(target, raised, lines)["status"] == "clear"


def test_shoulder_requires_printed_pad_and_unique_leader():
    t = dict(view="top", ref="H")
    bosses = [dict(view="top", ref="P", center=(10, 10), radius=3)]
    circles = [(7, 7, 13, 13)]
    checks = [dict(ref="H", bounds_mm=[11, 21, 21, 24])]
    lines = [((10, 20), (22, 20)), ((10, 20), (10, 2))]
    assert _shoulder(t, lines, circles, bosses, checks)["status"] == "conflict"
    assert _shoulder(t, lines, [], bosses, checks)["status"] == "unmeasured"
    assert _shoulder(t, lines + lines[1:], circles, bosses, checks)["status"] == "unmeasured"
    lines[1] = ((22, 20), (22, 2))
    assert _shoulder(t, lines, circles, bosses, checks)["status"] == "clear"


@pytest.mark.parametrize("status", ["clear", "unmeasured", "conflict"])
def test_failed_or_missing_measurement_stays_pending(tmp_path, monkeypatch, status):
    monkeypatch.setattr("cadmcp.leader_clearance.inspect_leaders",
                        lambda *args: [dict(ref="H", kind="boss", status=status)])
    proof = dict(status="verified")
    path = tmp_path / "print.pdf"
    CadService._check_leaders(path, None, proof, review=True, targets=[{}])
    pending = pending_native_drawings([dict(file="P.SLDDRW", basis="spec", native={}, pdf=proof)])
    assert pending == ([] if status == "clear" else ["P.SLDDRW"])
    if pending:
        with pytest.raises(CadError, match="unresolved leader"):
            CadService._check_leaders(path, None, {}, targets=proof["leader_clearance_targets"])
