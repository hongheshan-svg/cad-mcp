from copy import deepcopy

import pytest

from cadmcp.bridge_stock import audit_stock, compare_stock, resolve_offer, selected_bridge
from cadmcp.receiver_bridge import ReceiverBridge
from test_row_arm_flexure import _study
from test_row_receiver_bridge import _bridge, _moments, _pair, _process


def _offer(code, cost, setups=4, steps=6, **kwargs):
    return dict(dict(code=code, basis="trial", post_width_mm=26, post_thickness_mm=24,
                     arm_width_mm=34, arm_thickness_mm=16, joint_stiffness_nm_rad=175000,
                     processes=["base", "upper"], set_cost=cost, setups=setups, installation_steps=steps),
                **kwargs)


def _spec(*offers):
    values = _bridge().model_dump()
    for key in ("arm_width_mm", "arm_thickness_mm", "post_pitch_mm", "post_row_pitch_mm",
                "post_width_mm", "post_thickness_mm"):
        values.pop(key)
    preload = dict(basis="trial", evidence="trial", residual_min_N=120, opening_factor=1.3, processes=[
        _process("base", "bottom", "S14", 5, 6, 450, 560, .12),
        _process("low", "bottom", "S14", 5, 6, 75, 105, .02),
        _process("upper", "top", "S25", 16, 0, 450, 560, .12)])
    values.update(post_screws=_pair(preload=preload), moments=_moments(), flexure=_study(),
                  stock_search=dict(basis="trial", pitch_step_mm=3, edge_web_mm=1.2, between_web_mm=1.5,
                                    offers=offers))
    return values


def test_screen_each_offer_with_own_geometry_stiffness_and_allowed_processes():
    spec = ReceiverBridge(**_spec(
        _offer("bad", .03, post_thickness_mm=22.39),
        _offer("flex", .04, joint_stiffness_nm_rad=600),
        _offer("two", 12, setups=5),
        _offer("three", 12, steps=7),
        _offer("four", 12, post_width_mm=23, arm_width_mm=37),
        _offer("five", 11, post_width_mm=29, setups=2)))
    initial = spec.model_dump()
    seen = []

    def run(candidate):
        seen.append(candidate)
        assert [p.name for p in candidate.post_screws.preload.processes] == ["base", "upper"]
        issues = ["flexure"] if candidate.flexure.joint_stiffness_nm_rad < 1200 else []
        pair = dict(set_count=6, total_variable_cost=35 if candidate.post_width_mm == 29 else 25.6,
                    bottom=dict(process=dict(name="base")), top=dict(process=dict(name="upper")))
        return dict(issues=issues, receiver_bank=dict(bridge=dict(post_screws=dict(selected=pair))),
                    geometry=candidate.arm_width_mm)
    option = dict(park_offset_y_mm=215)
    compare_stock(spec, option, run)
    assert len(seen) == 5 and option["selected_stock"] == 4
    rows = option["stock_trials"]
    assert rows[0]["issues"] == ["post_pitch_grid"] and rows[1]["issues"] == ["flexure"]
    assert all("total_cost" not in trial for trial in rows[:2])
    assert rows[4]["total_cost"] == 97.6 < rows[5]["total_cost"]
    assert option["geometry"] == 37 and option["park_offset_y_mm"] == 215
    assert rows[4]["pitch_mm"] == [12, 12] and rows[5]["pitch_mm"] == [18, 12]
    assert selected_bridge(spec, option) == seen[3] and initial == spec.model_dump()


def test_no_offer_does_not_fall_back_to_a_fixed_bridge_or_supply():
    spec = ReceiverBridge(**_spec(_offer("x", 2)))
    option = {}
    compare_stock(spec, option, lambda _: dict(issues=["overload"], receiver_bank=dict(
        eligible=["A"], bridge=dict(post_screws=dict(selected={"unverified": True})))))
    assert option["selected_stock"] is None and not option["receiver_bank"]["eligible"]
    assert option["receiver_bank"]["bridge"]["post_screws"]["selected"] is None
    assert "no_bridge_stock" in option["issues"]
    with pytest.raises(ValueError, match="no selected"):
        selected_bridge(spec, option)
    spec.stock_search.edge_web_mm = 35
    option = {}
    compare_stock(spec, option, lambda _: pytest.fail("infeasible grid should not be evaluated"))
    assert option["issues"] == ["no_bridge_stock"]


def test_offer_contract_excludes_ambiguous_dimensions_and_unknown_bindings():
    src = _spec(_offer("A", 1))
    for edit in (dict(post_pitch_mm=14), dict(flexure=_study(alternatives_mm=[[36, 16]])),
                 dict(flexure=_study(joint_stiffness_nm_rad=2345)), dict(stock_search=None),
                 dict(post_screws=_pair())):
        with pytest.raises(ValueError):
            ReceiverBridge(**{**src, **edit})
    with pytest.raises(ValueError, match="duplicate"):
        ReceiverBridge(**_spec(_offer("A", 1), _offer("a", 2)))
    for procs in (["base", "low"], ["base", "upper", "base"], ["base", "other"]):
        with pytest.raises(ValueError, match="process"):
            ReceiverBridge(**_spec(_offer("A", 1, processes=procs)))


def test_rectangular_grid_checks_each_face_independently_of_corner_order():
    source = ReceiverBridge(**_spec(_offer("A", 1)))
    spec = resolve_offer(source, 0)
    bounds = ((-13, 168, 11), (13, 192, 145))
    sites = [dict(end=end, entry_mm=[x, y, plane]) for x in (-7.5, 7.5) for y in (186, 174)
             for end, plane in [("top", 145), ("bottom", 11)]]

    def check(rows):
        return audit_stock(spec, source.stock_search, rows, bounds)
    report = check(sites)
    assert report["matched"] and report["ends"]["bottom"]["projected_edge_mm"] == 1.5
    assert report["ends"]["top"]["between_mm"] == 4
    for i in range(3):
        changed = deepcopy(sites)
        changed[0]["entry_mm"][i] += .03
        assert not check(changed)["matched"]
    duplicate = deepcopy(sites)
    duplicate[0] = duplicate[2]
    assert not check(duplicate)["matched"]
    with pytest.raises(ValueError, match="four"):
        check(sites[1:])
    source.stock_search.pitch_step_mm = 4
    assert not check(sites)["matched"]
