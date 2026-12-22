import math

import pytest

from cadmcp.gateway.server import cad_screen_mount_play
from cadmcp.mount_play import MountPlay, screen_play
from cadmcp.tray_mount import TrayMount, plan_mount
from cadmcp.bridge_stock import compare_stock
from cadmcp.receiver_bridge import ReceiverBridge
from test_row_bridge_stock import _offer, _spec
from test_row_tray_mount import _mount, _trial


def _fit(**values):
    args = dict(basis="synthetic effective circular shank", hole_mm=[3.4, 3.46], body_mm=[2.94, 3],
                hole_center_mm=.012, body_center_mm=.012, point_error_mm=.03, assembly_margin_mm=.07,
                max_offset_mm=.95, max_refit_mm=1.9)
    return {**args, **values}


def _study(pitch=26, points=((0, 43),), **values):
    return MountPlay(fit=_fit(**values), sites_xy_mm=[[-pitch/2, 0], [pitch/2, 0]], points_xy_mm=points)


def test_clearance_budget_distinguishes_insertion_from_two_point_location():
    rejected = cad_screen_mount_play(_study())
    assert rejected["issues"] == ["mount_offset_bound", "mount_refit_bound"]
    assert rejected["insertion_radial_mm"] == .176
    assert rejected["required_pitch_mm"] == pytest.approx(27.91097386)
    assert rejected["clearance_budget"]["allowed_max_radial_mm"] < .26
    accepted = screen_play(_study(32, points=((0, 0), (-16, 0), (0, 43))))
    assert accepted["status"] == "screened" and not accepted["location_verified"]
    assert not accepted["production_release"]
    assert accepted["limiting_point_mm"] == (0, 43)
    assert accepted["points"][0]["offset_bound_mm"] == pytest.approx(.314)
    assert accepted["offset_bound_mm"] == pytest.approx(.284*math.hypot(43, 16)/16+.03)
    assert accepted["refit_bound_mm"] == pytest.approx(2*accepted["offset_bound_mm"])
    assert accepted["clearance_budget"]["allowed_max_radial_mm"] > .26
    assert accepted["required_pitch_mm"] == pytest.approx(rejected["required_pitch_mm"])
    assert screen_play(_study(32, max_refit_mm=1.65))["issues"] == ["mount_refit_bound"]
    assert screen_play(_study(32, assembly_margin_mm=.177))["issues"] == ["mount_insertion"]


def test_inverse_pitch_for_off_center_and_rotated_pair():
    point = (17, 39)
    q = screen_play(_study(points=[point]))
    pitch = q["required_pitch_mm"]
    assert screen_play(_study(pitch-.001, [point]))["issues"]
    assert not screen_play(_study(pitch+.001, [point]))["issues"]
    turned = MountPlay(fit=_fit(), sites_xy_mm=[(9, 22), (9, 0)], points_xy_mm=[(-30, 28)])
    assert screen_play(turned)["required_pitch_mm"] == pytest.approx(pitch)
    assert screen_play(_study(max_offset_mm=.22))["required_pitch_mm"] is None
    assert screen_play(_study(points=[(29, 0)], point_error_mm=0, max_offset_mm=.284))["required_pitch_mm"] == 58
    assert screen_play(_study(point_error_mm=0, max_offset_mm=.284))["required_pitch_mm"] is None


def test_decimal_limits_at_midpoint_and_unachievable_fit():
    trial = _study(points=[(0, 0)], hole_mm=[3.3, 3.3], body_mm=[3, 3],
                   assembly_margin_mm=.15, max_offset_mm=.4, max_refit_mm=.8,
                   point_error_mm=.25, hole_center_mm=0, body_center_mm=0)
    result = screen_play(trial)
    assert result["clearance_budget"]["nonempty"] and result["status"] == "screened"
    assert result["required_pitch_mm"] == 0 and not result["purchase_authorized"]
    assert not screen_play(_study(max_offset_mm=.04))["clearance_budget"]["nonempty"]


def test_bound_contains_sampled_rigid_transforms_and_isolated_example():
    holes = [(-15, -8), (15, -8), (15, 8), (-15, 8)]
    req = MountPlay(fit=_fit(), sites_xy_mm=holes, points_xy_mm=[(15, -40), (15, -70)])
    result = screen_play(req)
    assert result["span_mm"] == 34 and "required_pitch_mm" not in result
    assert result["points"][0]["offset_bound_mm"] < result["points"][1]["offset_bound_mm"]
    assert abs(result["trial_pivot_mm"][0]) < 1e-9
    for angle in (math.radians(result["trial_angle_deg"]), .003, -.008, 0):
        for delta in (0j, .02-.05j, -.06+.09j):
            factor = complex(math.cos(angle)-1, math.sin(angle))
            if max(abs(delta+factor*complex(*p)) for p in holes) > .284:
                continue
            for row in result["points"]:
                assert abs(delta+factor*complex(*row["xy_mm"])) <= row["offset_bound_mm"]
                assert row["isolated_refit_example_mm"] <= row["refit_bound_mm"]


def test_zero_play_interference_and_degenerate_patterns():
    zero = dict(hole_mm=[3, 3], body_mm=[3, 3], assembly_margin_mm=0, hole_center_mm=0, body_center_mm=0)
    assert screen_play(_study(**zero))["required_pitch_mm"] == 0
    blocked = screen_play(_study(body_mm=[3.47, 3.52]))
    assert blocked["issues"] == ["mount_insertion"] and blocked["points"] == []
    with pytest.raises(ValueError, match="duplicate"):
        _study(0)
    with pytest.raises(ValueError, match="inverted"):
        _study(hole_mm=[3.46, 3.3])
    with pytest.raises(ValueError):
        _study(points=[(float("nan"), 5)])


def test_tray_fails_before_price_when_a_far_pad_exceeds_limit():
    spec, shape, tray, loads = _trial()
    tray["parameters"]["PadH"] = 4
    spec.tray_mount = TrayMount(**_mount(), fit=_fit())
    shape["arm_size_mm"][0] = 36
    result, other = plan_mount(spec, shape, tray, 6, loads)
    assert other is None and not result["selected"]
    assert result["issues"] == ["mount_offset_bound", "mount_refit_bound"]
    shape["arm_size_mm"][0] = 40
    result, other = plan_mount(spec, shape, tray, 6, loads)
    assert result["selected"] and other["selected"] and result["play"]["status"] == "screened"
    with pytest.raises(ValueError, match="modelled"):
        TrayMount(**_mount(), fit=_fit(hole_mm=[3.15, 3.25]))


def _processes():
    return [dict(code=name, basis="trial", hole_mm=[3.4, maximum], hole_center_mm=error,
                 lot_cost=lot, piece_cost=unit, setups=setups)
            for name, maximum, error, lot, unit, setups in (
                ("standard", 3.46, .012, 0, 0, 0), ("mid", 3.44, .012, 0, .25, 0),
                ("piece", 3.42, .01, 0, 1.8, 1), ("batch", 3.42, .01, 7, .6, 2))]


def test_process_screen_keeps_requirements_fixed_and_accounts_per_group_and_lot():
    study = _study(processes=_processes())
    before = study.model_dump()
    for n, code, cost in [(1, "piece", 1.8), (5, "piece", 9), (6, "batch", 10.6), (8, "batch", 11.8)]:
        result = cad_screen_mount_play(study.model_copy(update={"quantity": n}))
        assert result["selected_process"]["code"] == code and result["selected_process"]["total_cost"] == cost
        assert [bool(v["issues"]) for v in result["process_trials"]] == [True, True, False, False]
        assert result["fit"]["body_mm"] == [2.94, 3.] and result["fit"]["max_offset_mm"] == .95
        assert not result["process_verified"] and not result["purchase_authorized"]
        assert result["insertion_radial_mm"] == .178 and result["required_pitch_mm"] == pytest.approx(25.54924421)
    assert before == study.model_dump()
    same = _processes()[2:]
    same[0].update(lot_cost=.7, piece_cost=.1, setups=4)
    same[1].update(lot_cost=.8, piece_cost=0)
    assert screen_play(_study(processes=same))["selected_process"]["code"] == "batch"
    assert screen_play(_study(32, processes=same))["selected_process"]["total_cost"] == .8
    failed = screen_play(_study(processes=_processes()[:2]))
    assert failed["selected_process"] is None and failed["status"] == "unresolved"
    assert "no_hole_process" in failed["issues"]
    assert screen_play(_study(32, processes=_processes()))["selected_process"]["code"] == "standard"


def test_process_inverse_limits_are_independent_and_clipped():
    limit = screen_play(_study())["process_limits"]
    lo, hi = limit["diameter_window_mm"]
    assert lo == 3.4 and 3.42 < hi < 3.43 and limit["max_hole_center_mm"] is None
    assert not screen_play(_study(hole_mm=[lo, hi-.00001]))["issues"]
    assert screen_play(_study(hole_mm=[lo, hi+.00001]))["issues"]
    assert screen_play(_study(32))["process_limits"]["max_hole_center_mm"] == .012
    limited = screen_play(_study(32, assembly_margin_mm=.185))["process_limits"]
    assert limited["max_hole_center_mm"] == .003 and limited["diameter_window_mm"][0] == 3.418
    assert screen_play(_study(18))["process_limits"]["diameter_window_mm"] is None


@pytest.mark.parametrize("change", [dict(hole_mm=[3.3, 3.42]), dict(hole_mm=[3.44, 3.41]),
                                    dict(hole_center_mm=.013), dict(code=" PIECE "), dict(piece_cost=-1),
                                    dict(point_error_mm=0), dict(setups=True)])
def test_process_rejects_wider_limits_or_invalid_quote(change):
    rows = _processes()
    rows[-1].update(change)
    with pytest.raises(ValueError):
        _study(processes=rows)


def test_process_changes_grand_total_and_cannot_override_model_diameter():
    spec, h, tray, loads = _trial()
    tray["parameters"]["PadH"] = 4
    spec.tray_mount = TrayMount(**_mount(), fit=_fit(processes=_processes()))
    tray["features"][2]["profile"]["center"] = [0, 40]
    h["arm_size_mm"][0] = 36
    result, pair = plan_mount(spec, h, tray, 6, loads)
    assert result["selected"]["combined_cost"] == 42.76 and pair["selected"]["total_variable_cost"] == 25.68
    assert result["selected"]["hole_process_cost"] == 10.6 and result["selected"]["hole_process"] == "batch"
    other = _processes()
    other[0].update(hole_mm=[3.402, 3.46])
    with pytest.raises(ValueError, match="modelled"):
        TrayMount(**_mount(), fit=_fit(processes=other))


def test_total_setups_then_installation_break_equal_batch_cost_across_blanks():
    offers = [_offer("narrow", 12, setups=1, steps=1, arm_width_mm=38),
              _offer("wide", 13.3, setups=2, steps=5, arm_width_mm=40)]
    bridge = ReceiverBridge(**_spec(*offers))

    def evaluate(candidate):
        wide = candidate.arm_width_mm == 40
        study = _study(32 if wide else 26, processes=_processes()).model_copy(update={"quantity": 10})
        play = screen_play(study)
        post = dict(set_count=10, total_variable_cost=25.6,
                    bottom=dict(process=dict(name="base")), top=dict(process=dict(name="upper")))
        tray = dict(pitch_mm=play["span_mm"], play=play,
                    selected=dict(combined_cost=32+play["selected_process"]["total_cost"], code="T10"))
        return dict(issues=[], receiver_bank=dict(bridge=dict(post_screws=dict(selected=post), tray_mount=tray)))

    result = {}
    compare_stock(bridge, result, evaluate)
    assert [v["total_cost"] for v in result["stock_trials"]] == [165, 165]
    assert [v["setups"] for v in result["stock_trials"]] == [3, 2]
    assert result["selected_stock"] == 1
    bridge.stock_search.offers[1].setups = 3
    compare_stock(bridge, result, evaluate)
    assert result["selected_stock"] == 0
    bridge.stock_search.offers[1].set_cost = 13.29
    compare_stock(bridge, result, evaluate)
    assert result["selected_stock"] == 1
