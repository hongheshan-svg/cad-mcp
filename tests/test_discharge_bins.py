import asyncio
import math
from types import SimpleNamespace

import pytest

from cadmcp.discharge_bins import DischargeBins, _speed, _throw, bin_trial
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.indexed_discharge import _screen
from cadmcp.learn.step_pair import _mounted
from test_guide_travel import box
from test_indexed_pickup import sample


def inputs():
    return dict(basis="trial", direct=dict(name="A", low_xy_mm=(-15, -12), high_xy_mm=(15, 12), z_mm=400),
                diverted=dict(name="B", low_xy_mm=(-15, 20), high_xy_mm=(15, 230), z_mm=400),
                speed_mm_s=(300, 1400))


def evaluate(q, sign=1, bypass=True):
    return bin_trial(q, [[-5, -4], [5, 4]], [sign*10, sign*20], sign, 100,
                     dict(axis=1, sign=1, tangent=.5, lip_mm=50, corridor_clear=True), bypass)


def test_analytic_extrema_cover_intermediate_launch_times():
    q = DischargeBins(**inputs())
    r = evaluate(q)
    assert r["direct"]["inside"] and not r["diverted"]["inside"]
    lo, hi = r["diverted"]["crossing_xy_mm"]
    for d in range(46, 55):
        for speed in range(300, 1401, 50):
            for z in (10, 15, 20):
                v = speed/math.sqrt(1.25)
                time = (math.sqrt((v*.5)**2+19620*(400-z-d*.5))-v*.5)/9810
                assert lo[1]+4-1e-8 <= d+v*time <= hi[1]-4+1e-8
    assert not r["entry_verified"] and not r["motion_authorized"] and not r["production_release"]


def test_window_limits_and_redesign_replay():
    q = DischargeBins(**inputs())
    assert evaluate(q)["downstream_shift_mm"] is None
    q.diverted.high_xy_mm = (15, 260)
    r = evaluate(q)
    assert r["direct"]["side_margins_mm"] == [[10, 10], [8, 8]]
    vmin, vmax = r["speed_window_mm_s"]
    assert vmin == 0 < vmax < 1400
    b = q.diverted
    for change, fits in ((.01, False), (-.01, True)):
        assert evaluate(q.model_copy(update=dict(speed_mm_s=(0, vmax+change))))["diverted"]["inside"] is fits
    trial = r["downstream_shift_mm"]
    low, high = trial["open_interval"]
    for shift, fits in ((low-.01, False), (trial["trial_xy_mm"][1], True), (high+.01, False)):
        moved = b.model_copy(update=dict(low_xy_mm=(-15, 20+shift), high_xy_mm=(15, 260+shift)))
        assert evaluate(q.model_copy(update=dict(diverted=moved)))["diverted"]["inside"] is fits
    a, c = r["raise_window_mm"]
    for rise, fits in ((a-.01, False), ((a+c)/2, True)):
        moved = b.model_copy(update=dict(z_mm=400-rise))
        assert evaluate(q.model_copy(update=dict(diverted=moved)))["diverted"]["inside"] is fits


@pytest.mark.parametrize("key", ["overlap", "label", "reversed", "empty"])
def test_bad_openings(key):
    arg = inputs()
    if key == "overlap":
        arg["diverted"]["low_xy_mm"] = (-15, 11)
    if key == "label":
        arg["diverted"]["name"] = "A"
    if key == "reversed":
        arg["speed_mm_s"] = (1, 0)
    if key == "empty":
        arg["direct"]["high_xy_mm"] = (-15, 3)
    with pytest.raises(ValueError):
        DischargeBins(**arg)


def test_unsupported_geometry_and_sign():
    q = DischargeBins(**inputs())
    q.direct.z_mm = q.diverted.z_mm = -400
    r = evaluate(q, -1, False)
    assert r["direct"] is None and r["diverted"] == evaluate(DischargeBins(**inputs()))["diverted"]
    q.diverted.low_xy_mm = (-4, 20)
    assert evaluate(q, -1)["issue"] == "cross_slope_miss"
    q.diverted.z_mm = -90
    assert evaluate(q, -1)["issue"] == "departure_or_height_unproven"
    assert _speed(10, 5, .5) is None
    assert _throw(0., 10., .5) == 0.


def test_thin_and_wide_targets():
    q = DischargeBins(**inputs())
    q.diverted.low_xy_mm = (-15, 225)
    q.speed_mm_s = (0, 1400)
    r = evaluate(q)
    assert r["downstream_shift_mm"] is None and r["raise_window_mm"] is None
    q.diverted.high_xy_mm = (15, 2000)
    assert evaluate(q)["speed_window_mm_s"][1] is None
    q.diverted.low_xy_mm = (-15, 39)
    q.speed_mm_s = (0, 0)
    assert evaluate(q)["diverted"]["inside"]


@pytest.mark.parametrize("feature", ["plain", "upstand", "hole", "flat"])
def test_step_to_bin_trial(feature):
    tray = box(-10, -12, 0, 20, 24, 2)
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse

    if feature == "upstand":
        tray = BRepAlgoAPI_Fuse(tray, box(-8, 11, -4, 16, 1, 5)).Shape()
    if feature == "hole":
        tray = BRepAlgoAPI_Cut(tray, box(1, 6, -1, 1, 1, 4)).Shape()
    pose = matmul(translate(0, -30, 40), rotate_xyz(0 if feature == "flat" else 30, 0, 0))
    q = SimpleNamespace(toward="+Y", stroke_mm=30, resolution_mm=.05, clearance_mm=.5,
                        allowance_xy_mm=(0., 0.), export_step=False, basis="test",
                        bins=DischargeBins(**inputs()), receiver=SimpleNamespace(source=SimpleNamespace(sha256="x")))
    r = _screen(q, {"part": box(-2, -2, -1, 4, 4, 2)}, _mounted(tray, pose[:3]), (0, 0, 1), None)
    b = r["bins"]
    assert b["direct"]["inside"]
    if feature == "plain":
        assert b["outlet"]["lip_mm"] == pytest.approx(12*math.cos(math.radians(30)))
        assert b["diverted"] and b["outlet"]["corridor_clear"]
    else:
        assert b["diverted"] is None and b["issue"] == "outlet_unproven"


def test_indexed_transfer_returns_both_outlet_trials(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    route, land, pickup = sample(tmp_path)
    bins = inputs()
    for bin_name in ("direct", "diverted"):
        bins[bin_name].update(low_xy_mm=[100, bins[bin_name]["low_xy_mm"][1]],
                              high_xy_mm=[136, bins[bin_name]["high_xy_mm"][1]])
    pose = matmul(translate(118, -40, 50), rotate_xyz(30, 0, 0))
    pickup.update(discharge=dict(basis="trial", toward="+Y", stroke_mm=40,
        receiver=dict(source=land["finish"]["fixed"]["plate"]["source"], pose_mm=pose),
        clearance_mm=.5, allowance_xy_mm=[.1, .1], release_above_mm=1, bins=bins))
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path/"ws", tmp_path/"out", read_allow=[tmp_path]), []))
    response = asyncio.run(server.mcp.call_tool("cad_plan_indexed_transfer",
        dict(request=route, landing=land, pickup=pickup))).structured_content
    assert response["ok"], response.get("error")
    assert len(response["pickup"]["trials"]) == 2
    for item in response["pickup"]["trials"]:
        b = item["discharge"]["bins"]
        assert b["direct"]["inside"] and not b["diverted"]["inside"]
        assert b["outlet"]["axis"] == 1 and b["outlet"]["sign"] == 1
        assert b["speed_window_mm_s"][0] > 0
        assert not b["entry_verified"] and not b["production_release"]
