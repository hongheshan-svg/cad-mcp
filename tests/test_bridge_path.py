from types import SimpleNamespace as Obj

import pytest

from cadmcp import bridge_path as path


@pytest.fixture
def box():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return lambda x, y=0, z=0: BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), 1., 1., 1.).Shape()


@pytest.mark.parametrize("direction", [-1, 1])
def test_midstroke_collision_with_opposing_motion(box, direction):
    r = path._leg({"TrayBolt1": box(0)}, {"Load": box(5*direction)}, 0, 6*direction,
                  {"Load": -4*direction}, lambda *_: .5, "Load")
    assert r["pairs"] == r["exact_pairs"] == 1
    assert r["issues"][0]["status"] == "blocked"
    assert r["issues"][0]["relative_stroke_mm"] == 10*direction


def test_contact_exception_excludes_fasteners_and_other_loads(box):
    r = path._leg({"StationRest": box(0), "TrayBolt1": box(0)}, {"work": box(1.5), "next": box(5)},
                  2, 0, {}, lambda *_: .5, "work")
    assert r["pairs"] == 3 and r["exact_pairs"] == 1
    assert r["issues"][0]["pair"] == ["TrayBolt1", "work"]
    assert r["issues"][0]["status"] == "gap_review"
    assert r["lower_bound_mm"] == pytest.approx(4)


def test_fault_branches_do_not_modify_normal_cycle(box, monkeypatch):
    rest = path.RECEIVER
    work = "Load1_0"
    parts = dict.fromkeys(("StationRest", "BridgeArm", "BridgePost", "BridgeShoe", "TrayBolt1", "TrayBolt2"), box(-.5))
    monkeypatch.setattr(path, "_placed", lambda *_: ({}, {work: box(.5, 0, 1), rest: box(.5)}))
    monkeypatch.setattr(path, "_seat", lambda *_: "three")
    steps = {k: dict(axis="Z", travels_mm={}) for k in path._ORDER}
    for name, d in [("insert", -10), ("insert_stop", -2), ("withdraw", 10), ("withdraw_stop", 2)]:
        shifts = {rest: d}
        if name.startswith("withdraw"):
            shifts[work] = d
        steps[name] = dict(axis="Y", travels_mm=shifts)
    steps["support"]["travels_mm"][rest] = 2
    chosen = dict(stages=steps, issues=[], park_offset_y_mm=10,
                  cycle=dict(stop={k: dict(overrun_mm=2) for k in ("insert", "withdraw")}))
    row = dict(active=1, pick_sweep=dict(status="screened", selected=0, candidates=[chosen]),
               pick_path=dict(undertravel_mm=2, pad_diameter_mm=1, gap_mm=.5, seat_role=work, drop_mm=0))
    cfg = Obj(gap_mm=4, tray_mount=Obj(plane_clearance=Obj(required_mm=4, loss_mm=.1),
                                      screws=Obj(recess_allowance_mm=.15)))
    calls = []

    def record(bodies, obstacles, axis, stroke, moves, gap_for, allowed):
        calls.append((path._box(bodies["StationRest"])[1][0], work in obstacles, allowed))
        assert gap_for("TrayBolt1", work) == 4.25
        return {}

    monkeypatch.setattr(path, "_leg", record)
    result = path._station(parts, row, None, cfg, 10, 0)
    states = dict(zip(result["stages"], calls, strict=True))
    assert states["support"] == (0, True, work)
    assert states["withdraw_stop"] == (10, True, work)
    assert states["empty_reset"] == (10, False, None)
    steps["withdraw_stop"]["travels_mm"].pop(work)
    with pytest.raises(ValueError, match="stop branch"):
        path._station(parts, row, None, cfg, 10, 0)


def test_adjacency_at_limit_and_unresolved_pairs_block_screening(monkeypatch, box):
    parts = dict.fromkeys(("StationRest", "BridgeArm", "BridgePost", "BridgeShoe", "TrayBolt1", "TrayBolt2"), box(0))
    settings = dict(receiver_bank=dict(bridge=dict(slide_z_mm=0)), park_offset_y_mm=0)
    stage = dict(pairs=1, exact_pairs=1, issues=[])
    monkeypatch.setattr(path, "_station", lambda _, x, *args: dict(station=x, x_mm=x, stages={"lift": stage}))

    def run(x):
        return path.screen_bridge_path(parts, [0, x], None, Obj(gap_mm=4), settings)

    assert run(5)["issues"] == [dict(reason="adjacent_receiver_gap")]
    assert run(6)["status"] == "screened"
    stage["issues"].append(dict(status="unresolved"))
    assert run(6)["status"] == "unresolved" and not run(6)["motion_verified"]
