import math

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
from cadmcp.locknut_access import LocknutAccess, _blank, _pose, _swing, screen_access

pytest.importorskip("OCP")
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakePrism
from OCP.gp import gp_Pnt, gp_Vec

from cadmcp.learn.step_pair import _mounted


def gauge(**overrides):
    defaults = dict(basis="clearance only", part_no="TEST", material="45#", thickness_mm=4,
                    width_mm=26, length_mm=110, opening_allowance_mm=.3, nose_mm=9, throat_mm=9,
                    required_land_mm=4, withdrawal_mm=50, clearance_mm=.3, swing_deg=30)
    return LocknutAccess(**(defaults | overrides))


def nut():
    poly = BRepBuilderAPI_MakePolygon()
    for angle in range(30, 360, 60):
        a = math.radians(angle)
        poly.Add(gp_Pnt(-3, math.sqrt(48)*math.cos(a), math.sqrt(48)*math.sin(a)))
    poly.Close()
    return BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(poly.Wire()).Face(), gp_Vec(6, 0, 0)).Shape()


def test_three_upper_approaches_and_reopened_gauge():
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-7, -120, -25), 14, 240, 8).Shape()
    q = gauge()
    report = screen_access(q, nut(), (0., 0.), {"Plate": plate}, _blank(q, 12.3))
    assert report["across_mm"] == 12 and report["saved_verified"]
    assert report["bidirectional_deg"] == [30, 90, 150]
    assert not report["motion_authorized"] and not report["torque_verified"]
    assert report["specs"]["drawing"]["title_block"]["designer"] == "AI"
    for d in report["directions"]:
        offset, rotation = d["place"]["offset"], d["place"]["rotate"]
        assert same_frame(matmul(translate(*offset), rotate_xyz(*rotation)), _pose(q, [0.]*3, d["angle_deg"]))
        assert d["nut_gap_mm"] == pytest.approx(.15)
        if d["angle_deg"] > 180:
            assert d["obstructions"][0]["neighbor"] == "Plate" and not d["swings"]
    with pytest.raises(ValueError, match="differs"):
        screen_access(q, nut(), (0., 0.), {"Plate": plate}, _blank(q, 12.4))


def test_obstacle_only_mid_swing():
    q = gauge(swing_deg=60)
    obstacle = BRepPrimAPI_MakeBox(gp_Pnt(-1, 70, 40), 2, 2, 2).Shape()
    blank = _blank(q, 12.3)
    from cadmcp.learn.translation import _distance
    for angle in (0, 60):
        tool = _mounted(blank, _pose(q, [0.]*3, angle)[:3])
        assert _distance(tool, obstacle, [0.]*3)[0] > q.clearance_mm
    result = _swing(q, [0.]*3, 0, 60, blank, {"post": obstacle})
    assert result["status"] == "blocked" and result["angle_deg"] == 30


def test_unknown_or_impossible_geometry():
    for change in [dict(thickness_mm=5.5), dict(opening_allowance_mm=2), dict(nose_mm=4),
                   dict(withdrawal_mm=12), dict(required_land_mm=8)]:
        result = screen_access(gauge(**change), nut(), (0., 0.), {})
        assert result["issues"] and not result["directions"] and "specs" not in result
    with pytest.raises(ValueError, match="hexagon"):
        screen_access(gauge(), nut(), (1., 0.), {})


def test_static_negative_control_cannot_pass_on_wrong_neighbor_or_wrong_volume(monkeypatch):
    from cadmcp.locknut_access import gauge_trial

    q = gauge(saved=dict(native="probe.SLDPRT", native_sha256="a"*64, configuration="cfg",
                         step="probe.step", sha256="b"*64),
              low=dict(angle_deg=270, readback=dict(structure="pose", structure_sha256="d"*64,
                                                    interference="check", interference_sha256="e"*64,
                                                    configuration="cfg", assembly_sha256="f"*64)))
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-7, -120, -25), 14, 240, 8).Shape()
    scene = {"Plate": plate}
    tool = _blank(q, 12.3)
    report = screen_access(q, nut(), (0., 0.), scene, tool)
    base = dict(assembly=dict(kind="assembly", name="Base", components=[
        dict(id="Plate", source="file:plate.SLDPRT", place=dict(mode="fixed", offset=[0., 0., 0.]))]),
        files={"plate.SLDPRT": dict(sha256="c"*64, configuration="cfg")},
        guide_overlap_mm3=0., rod_intersection_box_mm=[0.]*6)
    hit = dict(components=["plate-1", "gauge-1"], volume_mm3=832.)
    monkeypatch.setattr("cadmcp.traverse_bridge._capture", lambda *a: dict(
        instances=dict(Plate="plate-1", Gauge="gauge-1"), other_interferences=[hit],
        guide_consistent=True, drive_bridge_box_consistent=True, drive_bridge_volume_consistent=True))

    def run():
        return gauge_trial(q, "low", report, base, tool, scene, {}, 0., False)
    r = run()
    assert r["readback"]["static_prediction_matched"] and r["expected_static_overlap_mm3"]["Plate"] == pytest.approx(832.)
    assert len(base["assembly"]["components"]) == 1 and not r["production_release"]
    hit["volume_mm3"] = 800.
    with pytest.raises(ValueError, match="prediction"):
        run()
    hit.update(volume_mm3=832., components=["rail-1", "gauge-1"])
    with pytest.raises(ValueError, match="prediction"):
        run()
