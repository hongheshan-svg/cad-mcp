"""Pitch circle observations in the same right-handed frame on both cheeks."""
import json
import math

import pytest

from cadmcp.learn.arc_washer import _sweep
from cadmcp.learn.port_body import _cut
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted
from cadmcp.learn.trunnion_slots import measure_trunnion_slots

pytest.importorskip("OCP")
from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
from OCP.gp import gp_Vec
from cadmcp.learn.step_access import _cylinder


def mounted(body):
    return _mounted(body, [[0, 0, 1, 0], [1, 0, 0, 2], [0, 1, 0, -15]])


def cheek(x, *, bias=0., blind=False, relief=False, obstruction=False):
    stock = _box(-25, 25, -25, 25, x, x+5)
    for theta in (0., 180.):
        a = math.radians(theta+bias)
        face = _sweep((0., 0.), 17., a-.5, a+.5, x-1, 2.)
        tool = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, 5 if blind else 7)).Shape()
        stock = _cut(stock, tool)
    if relief:
        stock = _cut(stock, _cylinder((-15, 0, 0), (0, 0, 1), .35, x-1, x+6))
    if obstruction:
        stock = _cut(stock, _cylinder((0, 0, x+2), (1, 0, 0), .2, 12, 16))
    return mounted(stock)


def block(*, missing=False, offset=0., diameter=2.):
    stock = _box(-25, 25, -25, 25, -10, 10)
    for i in range(4):
        t = i*math.pi/2
        axis = (17*math.cos(t), 17*math.sin(t), 0.)
        stock = _cut(stock, _cylinder(axis, (0, 0, 1), 1., -11, -6))
        if missing and i == 0:
            continue
        t += offset
        stock = _cut(stock, _cylinder((17*math.cos(t), 17*math.sin(t), 0.), (0, 0, 1), diameter/2, 6, 11))
    return mounted(stock)


def test_real_step_clear_at_both_ends_but_blocked_between(tmp_path):
    from hashlib import sha256

    from cadmcp.gateway.trunnion import check
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_pair import _bounds, _write_step
    from cadmcp.policy import Policy

    def save(name, data):
        path = tmp_path/name
        path.write_bytes(data)
        return dict(file=str(path), sha256=sha256(data).hexdigest())

    def shaft(r, a, b):
        return _cylinder((0, 0, -15), (0, 1, 0), r, a, b)

    def member(name, obj):
        return dict(part=save(name+".step", _write_step(obj)), pose=translate(0, 0, 0))

    models, data = _roundtrip(dict(left=cheek(-15), right=cheek(10),
                                   holder=_cut(block(), shaft(3, -30, 30)),
                                   tube=_cut(shaft(3, -32, 37), shaft(2, -33, 38)),
                                   base=_box(-5, 5, -30, 30, 20.8, 25)))
    parts = dict(key=member("key", _box(-2, 2, -18, -16, 10, 15)),
                 bottom=member("bottom", _cut(shaft(5, -32, -23.3), shaft(3, -33, -22))),
                 top=member("top", _cut(shaft(5, 27, 37), shaft(3, 26, 38))))
    spec = dict(basis="fixture", scene=save("posed.step", data), attached=parts,
                bounds_mm={k: _bounds(v) for k, v in models.items()},
                cheeks=["left", "right"], block="holder", tube="tube", tube_stops=[["bottom"], ["top"]],
                pivot_yz_mm=[2, -15], tube_xz_mm=[0, -15], tube_od_mm=6, pitch_radius_mm=17,
                travel_deg=[-45, 45], clearance_mm=.01, loss_mm=.01, probe_mm=.01, angle_resolution_deg=.2,
                bolt=dict(basis="trial", diameter_mm=3, length_mm=8, stack_mm=.5, axial_pm_mm=.1,
                          incomplete_mm=.1, engagement_mm=2, floor_mm=.2, radial_loss_mm=.05,
                          radial_gap_mm=.05, minimum_spacing_mm=6, per_slot=1))
    ref = save("fixture.json", json.dumps(spec).encode())
    policy = Policy(tmp_path/"work", tmp_path/"hold", read_allow=[tmp_path])
    result = check(policy, ref["file"], ref["sha256"], True)
    assert "pitch_clearance_violation" in result["issues"] and not result["motion_authorized"]
    assert result["outer_tube"]["end_planes_mm"] == pytest.approx([0., .3], abs=1e-5)
    row, = [p for p in result["pairs"] if p["moving"] == "key" and p["fixed"] == "base"]
    samples = {v["angle_deg"]: v for v in row["samples"]}
    assert samples[-30]["overlap_mm3"] > 0 and row["prefix_deg"][0] > -30
    assert not any(v["angle_deg"] in (0, -45) for v in result["witnesses"])


def test_wrapping_angle_and_local_relief_preserve_a_complete_passage():
    result = measure_trunnion_slots(cheek(-15, relief=True), cheek(10, relief=True), block(), [2, -15], 17.)
    json.dumps(result, allow_nan=False)
    assert result["holes_deg"] == [0, 90, 180, 270]
    assert result["spans_mm"] == [[-15, -10], [10, 15]]
    assert result["slot_width_mm"] == pytest.approx(4.) and result["depth_mm"] == 5.
    assert result["slots_deg"][1] == pytest.approx([360-math.degrees(.5), 360+math.degrees(.5)])
    assert result["slots"][0]["relief_deg_radius_mm"] == [[180., .35]]
    assert result["pilot_mm"] == 2. and len(result["holes"]) == 8
    assert not result["thread_verified"]


@pytest.mark.parametrize("defect", ["omitted", "wrong_phase", "wrong_diameter", "wrong_slot",
                                     "blind", "side_hole", "backwards", "axis"])
def test_mismatched_pairs_or_interrupted_wall(defect):
    left = cheek(-15)
    right = cheek(10, bias=.1 if defect == "wrong_slot" else 0.,
                  blind=defect == "blind", obstruction=defect == "side_hole")
    part = block(missing=defect == "omitted", offset=.02 if defect == "wrong_phase" else 0.,
                 diameter=2.1 if defect == "wrong_diameter" else 2.)
    if defect == "backwards":
        left, right = right, left
    with pytest.raises(ValueError):
        measure_trunnion_slots(left, right, part, [2, -15.1 if defect == "axis" else -15], 17.)
