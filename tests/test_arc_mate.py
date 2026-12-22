import base64
import hashlib
import json
import math

import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
from OCP.gp import gp_Pnt, gp_Trsf
from cadmcp.arc_mate import ArcMate, size_plate
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.arc_mate import design_arc_mate
from cadmcp.learn.arc_slot import _body, inspect_arc_slots
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted, _volume, _write_step
from test_arc_slot import tool, cut


def ref(key):
    return dict(file=key, sha256="a"*64)


def kit(**changes):
    return dict(basis="test only", thread="M6", length_mm=18., shank_min_mm=5.9,
                head_diameter_mm=10., head_height_mm=6., washer_outer_mm=16., washer_inner_mm=6.5,
                washer_thickness_mm=1., tool_diameter_mm=17., radial_shift_mm=0.) | changes


def request(**changes):
    return ArcMate(**(dict(source=ref("fixed"), neighbors={}, basis="test", pivot_mm=(2., -1.),
                           required_deg=(-15., 15.), allowance_mm=.1, axial_loss_mm=.25,
                           min_engagement_mm=6., min_tip_gap_mm=.5, min_area_mm2=4.,
                           thickness_mm=10., bore_mm=12., min_web_mm=6., stock_step_mm=2.,
                           hole_step_mm=.01, max_size_mm=(105., 90.), tools_clear_mm=35.,
                           kits=dict(base=kit()), project="Review", revision="01", part_no="Probe",
                           material="S45C", surface_treatment="待核") | changes))


@pytest.fixture(scope="module")
def source():
    stock = _box(-50., 54., -53., 51., 0., 9.)
    tr = gp_Trsf()
    tr.SetScale(gp_Pnt(2., -1., 0.), 3.)
    for angle in (0., 180.):
        stock = cut(stock, BRepBuilderAPI_Transform(tool(angle-25., angle+25.), tr, True).Shape())
    return _write_step(stock)


@pytest.fixture(scope="module")
def example(source):
    return design_arc_mate(request(), lambda ref: source)


def test_symmetric_plate_and_independent_step(example):
    r = example
    row = r["candidates"]["base"]
    assert not row["issues"] and row["washer"]["passed"] and row["upper_land"]["passed"]
    assert sorted(row["centers_mm"]) == [[-36., 0.], [36., 0.]]
    assert row["washer_float_mm"] == pytest.approx(.3)
    result = r["trial"]
    assert result["pose"] == translate(2., -1., 9.)
    assert result["scene"]["solid_count"] == 8
    assert result["job"]["part"]["features"][1]["type"] == "tapped"
    assert result["job"]["drawing"]["title_block"]["designer"] == "AI"
    assert not r["motion_authorized"] and not r["production_release"] and not r["purchase_authorized"]
    dumped = json.dumps(r, allow_nan=False)
    data = base64.b64decode(json.loads(dumped)["trial"]["plate"]["step_base64"])
    assert hashlib.sha256(data).hexdigest() == result["plate"]["sha256"]


@pytest.mark.parametrize("shift", [0., .5])
def test_export_wrong_location_same_volume(source, example, shift):
    data = base64.b64decode(example["trial"]["plate"]["step_base64"])
    solid, _ = _body(data, "Z")
    moved = _mounted(solid, translate(shift, 0., 0.)[:3])
    assert _volume(moved) == pytest.approx(_volume(solid))
    r = design_arc_mate(request(built=ref("plate")),
                        lambda s: source if s.file == "fixed" else _write_step(moved))
    if shift:
        assert not r["trial"] and "built_plate_mismatch" in r["candidates"]["base"]["issues"]
    else:
        assert r["trial"]["built"]["same_solid"]


def test_intermediate_tool_obstacle_and_upper_entry(source):
    # The small obstruction at +7.5 degrees clears all three static checks.
    t = math.radians(7.5)
    x, y = 2+44.45*math.cos(t), -1+44.45*math.sin(t)
    for angle in (-15, 0, 15):
        a = math.radians(angle)
        assert math.dist((x, y), (2+36*math.cos(a), -1+36*math.sin(a))) > 8.6+.08
    tool = _box(x-.05, x+.05, y-.05, y+.05, -25, -20)
    above = _box(1, 2, 0, 1, 35, 38)
    neighbors = {k: dict(part=ref(k), pose=translate(0, 0, 0)) for k in ("tool", "upper")}
    data = dict(fixed=source, tool=_write_step(tool), upper=_write_step(above))
    r = design_arc_mate(request(neighbors=neighbors), lambda s: data[s.file])
    issues = r["candidates"]["base"]["issues"]
    assert not r["trial"] and "plate_entry_unproven:upper" in issues
    assert any("neighbor_access:tool" in problem for problem in issues)
    assert any(r["neighbor"] == "tool" and r["envelope_overlap_mm3"] > 0 for r in r["candidates"]["base"]["access"])


def test_length_changes_do_not_share_axial_result(source):
    q = request(kits={"short": kit(length_mm=15), "fit": kit(), "long": kit(length_mm=21)})
    r = design_arc_mate(q, lambda s: source)
    assert r["trial"]["key"] == "fit"
    assert r["candidates"]["short"]["issues"] == ["engagement"]
    assert r["candidates"]["long"]["issues"] == ["tip_gap"]


def test_round_after_centering_required_signed_turn(source):
    slots = inspect_arc_slots(source)["slots"]
    q = request(required_deg=(-5, 25))
    _, row = size_plate(q, q.kits["base"], slots)
    assert not row["issues"]
    assert max(x for x, y in row["centers_mm"]) == pytest.approx(36*math.cos(math.radians(10)), abs=.006)
    q = request(required_deg=(-30, 30))
    _, row = size_plate(q, q.kits["base"], slots)
    assert "travel" in row["issues"]


@pytest.mark.parametrize("changes", [dict(required_deg=[1., 20.]), dict(trial_key="unknown"),
                                     dict(kits={"x": kit(shank_min_mm=6.1)}),
                                     dict(kits={"x": kit(washer_inner_mm=6.)})])
def test_invalid_inputs(changes):
    with pytest.raises(ValidationError):
        request(**changes)


def test_multiple_candidates_need_trial_key(source):
    r = design_arc_mate(request(kits={"a": kit(), "b": kit(length_mm=17)}), lambda s: source)
    assert r["reason"] == "choose_trial" and not r["trial"]
    assert not r["selection_review"]["preferred"]


def test_side_feed_checks_full_slide_and_landing(source):
    # At Z=35 the plate is clear at its final height, but cannot be dropped in.
    # The west stop is outside the final envelope and inside the horizontal route.
    shapes = {"roof": _box(16, 20, 0, 2, 35, 38), "west": _box(-70, -65, 0, 2, 15, 17)}
    refs = {k: dict(part=ref(k), pose=translate(0, 0, 0)) for k in shapes}
    data = dict(fixed=source, **{k: _write_step(v) for k, v in shapes.items()})
    def evaluate(**options):
        return design_arc_mate(request(neighbors=refs, **options), lambda s: data[s.file])

    blocked = evaluate()
    assert not blocked["trial"]
    entry = blocked["candidates"]["base"]["entry"]
    assert entry["axial_sweep_overlap_mm3"]["roof"] == pytest.approx(24)
    result = evaluate(side_entry_lift_mm=5.)
    assert result["trial"] and not result["motion_authorized"]
    entry = result["candidates"]["base"]["entry"]
    assert entry["clear_sides"] == ["+X", "-Y", "+Y"]
    assert entry["side_routes"]["-X"]["reserve_mm"] == 0
    assert entry["side_routes"]["+X"]["bottom_centers_mm"][1:] == [[2., -1., 14.], [2., -1., 9.]]
    assert "handling_fixture" in result["pending"]
    assert not evaluate(side_entry_lift_mm=30.)["trial"]  # The descent crosses the roof.
    with pytest.raises(ValidationError):
        request(side_entry_lift_mm=.25)


def test_central_bore_remains_open_in_vertical_sweep(source):
    probe = _box(1., 3., -2., 0., 35., 37.)
    data = dict(fixed=source, probe=_write_step(probe))
    refs = dict(probe=dict(part=ref("probe"), pose=translate(0, 0, 0)))
    result = design_arc_mate(request(neighbors=refs), lambda s: data[s.file])
    row = result["candidates"]["base"]
    assert row["entry"]["axial_sweep_overlap_mm3"] == {"probe": 0}
    assert row["issues"] == ["plate_entry_unproven:probe"]


def test_gateway_rejects_changed_neighbour(tmp_path, source, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    path = tmp_path/"source.step"
    path.write_bytes(source)
    monkeypatch.setattr(server, "_svc", CadService(Policy(tmp_path, tmp_path/"hold"), []))
    q = request(source=dict(file=str(path), sha256=hashlib.sha256(source).hexdigest()),
                neighbors={"changed": dict(part=dict(file=str(path), sha256="b"*64), pose=translate(0, 0, 0))})
    assert not server.cad_design_arc_mate(q)["ok"]
