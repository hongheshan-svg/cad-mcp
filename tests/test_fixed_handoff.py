from types import SimpleNamespace

import pytest

from cadmcp.finger_imprint import FingerImprint
from cadmcp import fixed_handoff
from cadmcp.fixed_handoff import FixedHandoff, check_fixed_handoff
from cadmcp.learn.contact_sweep import contact_sweep
from cadmcp.learn.step_pair import _common, _mounted
from cadmcp.ir.assembly_resolve import translate


def box(x, y=0., z=0., size=1.):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), size, size, size).Shape()


@pytest.mark.parametrize("distance", [5., -5.])
def test_middle_collision_even_with_clear_endpoints(distance):
    moving, fixed = box(0), box(distance/2)
    assert not _common(moving, fixed)
    assert not _common(_mounted(moving, translate(distance, 0, 0)[:3]), fixed)
    hit = contact_sweep(moving, fixed, [distance, 0, 0])
    assert hit["status"] == "overlap" and hit["at"] == "sweep"
    assert hit["prism_intersection_mm3"] == pytest.approx(1.)
    assert not hit["clearance_verified"]


def test_slide_off_and_reverse_entry_are_distinct():
    a, b = box(0), box(1)
    assert contact_sweep(a, b, [0, 2, 0])["status"] == "no_nominal_overlap"
    assert contact_sweep(a, b, [-2, 0, 0])["status"] == "no_nominal_overlap"
    assert contact_sweep(a, b, [.5, 0, 0])["at"] == "end"
    assert contact_sweep(a, a, [-2, 0, 0])["at"] == "start"
    assert contact_sweep(a, b, [2, 0, 0], face_limit=0)["status"] == "unresolved"
    with pytest.raises(ValueError, match="finite"):
        contact_sweep(a, b, [float("nan"), 0, 0])


def test_curved_envelope_alone_never_proves_interference():
    fixed = box(2.4, -.1, .1, .2)
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder

    moving = BRepPrimAPI_MakeCylinder(1, 1).Shape()
    result = contact_sweep(moving, fixed, [5, 0, 0])
    assert result["status"] == "unresolved" and result["unresolved_faces"]
    assert contact_sweep(moving, fixed, [0, 0, 1])["status"] == "box_separated"


def test_prism_failure_reverses_relative_motion_but_boolean_conflict_does_not(monkeypatch):
    a, b = box(0), box(2.5)
    attempts = []

    def check(moving, fixed, delta):
        attempts.append(delta)
        if len(attempts) == 1:
            raise fixed_handoff.PrismMismatch("test prism")
        return contact_sweep(moving, fixed, delta)

    monkeypatch.setattr(fixed_handoff, "contact_sweep", check)
    start, end = [(0, 0, 0)]*2, [(5, 0, 0), (0, 0, 0)]
    result = fixed_handoff._pair([a, b], start, end, 0, 1, {})
    assert result["indices"] == [1, 0] and result["reverse_frame"]
    assert result["status"] == "overlap" and attempts == [(5, 0, 0), (-5, 0, 0)]

    def conflict(moving, fixed, delta):
        attempts.append(delta)
        raise ValueError("inconsistent intersection")

    monkeypatch.setattr(fixed_handoff, "contact_sweep", conflict)
    assert fixed_handoff._pair([a, b], start, end, 0, 1, {})["status"] == "unresolved"
    assert len(attempts) == 3


def trial(shift=2., travel=4., roles=None):
    return FixedHandoff(basis="trial", shift_mm=shift, surroundings=roles if roles is not None else {
        "mount": ["frame"], "cylinder": ["frame", "rod"], "coupler": ["head"]},
        guide=dict(drive=dict(basis="captured", axis="X", extends_toward="-", rail_mm=[0, 60],
                              carriage_mm=[3, 10], retracted_tip_mm=20, mating_face_mm=10,
                              projection_mm=0, stroke_mm=15, required_offsets_mm=[0, travel]),
                   budget=dict(basis="test", guide_error_mm=0, guide_reserve_mm=0,
                               drive_error_mm=0, retract_reserve_mm=0, extend_reserve_mm=0, stop_errors_mm={})))


def run(cfg):
    roles = dict(product="part", drive="base")
    stages = dict(open=dict(part=[0, 0, 0], base=[0]*3), exit=dict(part=[-4, 0, 0], base=[0]*3))
    spec = SimpleNamespace(drive="drive", paths=["drive", "product", "top", "bottom"], product="product")
    candidate = dict(fingers=[dict(path=name, ends={k: dict(finger_from_imprint_mm=[0, d, 0])
                                                    for k in stages}) for name, d in (("top", 1), ("bottom", -1))])
    solids = [box(0, i*3) for i in range(7)]
    outside = [("mount", 0, [4, 12, 0, 5, 13, 1], "base"),
               ("cylinder", 0, [20, 30, 0, 25, 31, 1], "base"),
               ("cylinder", 1, [20, 30, 0, 21, 31, 1], "base"),
               ("coupler", 0, [10, 30, 0, 11, 31, 1], "base")]
    return check_fixed_handoff(cfg, spec, roles, stages, candidate, {0: -1, 2: 1}, solids, outside, .25, None, None)


def test_midpoint_moves_only_the_bound_rod_and_keeps_nut_at_joint():
    cfg = trial(roles={"cylinder": ["frame", "rod", "rod"], "coupler": ["head"]})
    spec = SimpleNamespace(paths=["drive"], drive="drive")
    obstacles = [(k, i, [0, 0, 0, 1, 1, 1], "base")
                 for k, roles in cfg.surroundings.items() for i in range(len(roles))]
    placed = fixed_handoff._outside(cfg, spec, {"drive": "base"}, obstacles, [2, 0, 0],
                                    ("cylinder", 1, (-1.6, 0., 0.)))
    offsets = {(row["path"], row["body_index"]): bounds[0][0] for row, bounds in placed}
    assert offsets == pytest.approx({("cylinder", 0): -2., ("cylinder", 1): -11.6,
                                    ("cylinder", 2): -10., ("coupler", 0): 0.})


def test_receiver_static_rod_rebased_and_frame_stays_put():
    r = run(trial())
    a = r["stages"]["exit"]
    assert r["status"] == "hold" and not r["motion_authorized"] and not r["production_release"]
    assert len(a["local_pairs"]) == 21
    assert a["end_mm"][0] == a["end_mm"][6] == (0, 0, 0)
    assert a["end_mm"][1] == a["end_mm"][3] == (4, 1, 0)
    assert a["end_mm"][4] == (4, 0, 0)
    shifts = {row["role"]: row["pickup_frame_offset_mm"] for row in r["surroundings"]}
    assert shifts == dict(rod=(-10, 0, 0), head=(0, 0, 0), frame=(-2, 0, 0))
    assert {tuple(row["indices"]) for row in a["candidates"]} == {(4, 10), (7, 9)}
    assert "surrounding_needs_exports" in r["issues"]


def test_invalid_guide_window_incomplete_roles_or_mismatched_path():
    assert run(trial(shift=7))["issues"] == ["outside_guide_window"]
    with pytest.raises(ValueError, match="every surrounding"):
        run(trial(roles={}))
    with pytest.raises(ValueError, match="entire relative"):
        run(trial(travel=3))
    with pytest.raises(ValueError, match="receiver pitch"):
        FingerImprint(basis="trial", closures_mm=[.1], tip_keepout_mm=1, max_angle_deg=5,
                      fixed_handoff=trial())
