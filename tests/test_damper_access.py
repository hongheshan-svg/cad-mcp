from types import SimpleNamespace

import pytest

from cadmcp.damper_setting import DamperAccess, DamperSetting
from cadmcp.ir.assembly_resolve import identity, translate
from test_damper_setting import settings


def access(**kwargs):
    return DamperAccess(**(dict(basis="assumed phase", part_no="T01", material="45#", thickness_mm=4,
                                width_mm=26, length_mm=110, opening_allowance_mm=.3, nose_mm=9, throat_mm=9,
                                required_land_mm=4, withdrawal_mm=50, clearance_mm=.3,
                                swing_deg=6, phase_error_deg=3) | kwargs))


def test_bounded_offset_needs_registered_occurrences():
    with pytest.raises(ValueError, match="assembly"):
        DamperSetting(**settings(access=access()))
    with pytest.raises(ValueError, match="90"):
        access(swing_deg=75, phase_error_deg=20)
    with pytest.raises(ValueError):
        access(phase_error_deg=0)
    with pytest.raises(ValueError, match="slot depth"):
        access(alternate_nose_mm=9.1)


def test_direction_can_fail_only_during_withdrawal_at_uncertain_phase():
    pytest.importorskip("OCP")
    from cadmcp.damper_access import _clocking
    from cadmcp.locknut_access import screen_access
    from test_locknut_access import gauge, nut
    from test_guide_travel import box

    q = gauge(swing_deg=10)
    # Insertion along +Z at 90 degrees clears, a rotated approach hits the
    # obstacle beyond the handle end. Swing at final insertion still clears.
    obstacles = {"peg": box(-1, 16, 135, 2, 2, 2)}
    report = screen_access(q, nut(), [0., 0.], obstacles)
    assert 90 in report["bidirectional_deg"]
    _clocking(q, report, 5., obstacles)
    row = next(r for r in report["directions"] if r["angle_deg"] == 90)
    assert row["clocking"]["status"] == "blocked" and 90 not in report["phase_clear_deg"]


def test_two_nuts_reuse_one_profile_and_keep_proxy_bodies():
    pytest.importorskip("OCP")
    from cadmcp.damper_access import check_access
    from cadmcp.learn.step_pair import _mounted
    from test_locknut_access import nut
    from test_guide_travel import box

    e = SimpleNamespace(reference_frame_mm=identity(),
                        **{k: SimpleNamespace(path=k) for k in ("seat", "stop", "damper", "collar")})
    a = nut()
    b = _mounted(nut(), translate(30, 0, 0)[:3])
    scene = {"barrel": box(-10, -2, -2, 55, 4, 4)}
    parts = {"adjacent": ("f", "cfg", identity())}
    boxes = {"adjacent": [[50, 0, 0, 60, 2, 8], [70, 1, 2, 78, 2, 7]]}
    r = check_access(access(), e, a, b, scene.copy(), parts, boxes, None)
    assert not r["issues"] and len(r["proxy_bodies"]) == 2
    assert all(len(n["phase_clear_deg"]) == 6 for n in r["nuts"].values())
    assert r["specs"]["drawing"]["title_block"]["designer"] == "AI" and not r["motion_authorized"]
    assert not r["actual_clocking_verified"] and not r["torque_verified"]
    boxes["adjacent"].append([25, -40, -40, 35, 40, 40])
    blocked = check_access(access(), e, a, b, scene.copy(), parts, boxes, None)
    assert blocked["issues"] == ["front_access_unproven"] and not blocked["specs"]
    with pytest.raises(ValueError, match="concentric"):
        check_access(access(), e, a, _mounted(b, translate(0, 1, 0)[:3]), scene.copy(), parts, boxes, None)


def test_second_registration_preserves_opening_depth_and_retains_first_failure():
    pytest.importorskip("OCP")
    from cadmcp.damper_access import check_access
    from cadmcp.learn.step_pair import _mounted
    from test_locknut_access import nut
    from test_guide_travel import box

    e = SimpleNamespace(reference_frame_mm=identity(),
                        **{k: SimpleNamespace(path=k) for k in ("seat", "stop", "damper", "collar")})
    scene = {"barrel": box(-10, -2, -2, 55, 4, 4)}
    q = access(nose_mm=12., throat_mm=6., alternate_nose_mm=9.)
    a = nut()
    r = check_access(q, e, a, _mounted(a, translate(30, 0, 0)[:3]), scene, {}, {}, None)
    assert r["baseline"]["issues"] and not r["issues"]
    assert r["specs"]["part"]["parameters"]["Depth"] == 18.
    assert r["specs"]["drawing"]["title_block"]["revision"] == "T2"
    assert r["nose_mm"] == r["throat_mm"] == 9.


def test_compound_containment_is_not_positive_separation():
    pytest.importorskip("OCP")
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound
    from cadmcp.learn.translation import _distance
    from test_guide_travel import box

    group = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(group)
    builder.Add(group, box(-8, 0, 0, 3, 3, 3))
    builder.Add(group, box(0, 0, 0, 8, 8, 8))
    small = box(1, 2, 2, 2, 2, 2)
    for first, second in [(group, small), (small, group)]:
        assert _distance(first, second, (0, 0, 0)) == pytest.approx((0, 8))
    assert _distance(small, group, (9, 0, 0)) == pytest.approx((2, 0))
