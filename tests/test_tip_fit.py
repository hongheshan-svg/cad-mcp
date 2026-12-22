import pytest

from cadmcp.tip_approach import TipApproach
from cadmcp.tip_fit import fit_study


def study(bands, bore, travel, **limits):
    scenario = dict(basis="sensitivity only", max_axis_offset_mm=0, bore_diameter_loss_mm=0,
                    tip_diameter_gain_mm=0, initial_gap_loss_mm=0, check_travel_mm=travel)
    scenario.update(limits)
    req = TipApproach(entry="low_x", initial_gap_mm=1, fit_study=scenario, tip=dict(
        basis="test", bands=[dict(x_min_mm=a, x_max_mm=b, radius_at_min_mm=r, radius_at_max_mm=q)
                             for a, b, r, q in bands]))
    return fit_study(req, bore)


def test_critical_shoulder_is_behind_final_position():
    result = study([(0, 1, 2, 2), (1, 5, 1, 1)], [(0, 1.9), (1, 3)], [5])
    row, = result["checks"]
    assert row["status"] == "overlap" and row["critical_penetration_mm"] == 0
    assert row["remaining_radial_gap_mm"] == pytest.approx(-.1)


def test_parallel_offset_and_diameter_limits():
    result = study([(0, 5, 1, 3.5)], [(0, 3), (1, 2), (6, 2)], [0, 3.25, 3.3, 3.5],
                   bore_diameter_loss_mm=.1, tip_diameter_gain_mm=.2, initial_gap_loss_mm=.2,
                   max_axis_offset_mm=.1)
    assert result["radial_consumption_mm"] == pytest.approx(.25)
    assert result["earliest_travel_mm"] == pytest.approx(3.3)
    assert [r["status"] for r in result["checks"]] == ["before_entry", "clear", "contact", "overlap"]
    assert result["checks"][1]["axis_offset_contact_limit_mm"] == pytest.approx(.125)
    assert not result["production_release"]


def test_no_contact_through_known_length():
    result = study([(0, 5, 1, 1)], [(0, 3), (1, 2)], [6])
    assert result["earliest_travel_mm"] is None
    assert result["checks"][0]["remaining_radial_gap_mm"] == 1


@pytest.mark.parametrize("limits", [dict(initial_gap_loss_mm=1.01), dict(max_axis_offset_mm=2),
                                    dict(bore_diameter_loss_mm=4), dict(check_travel_mm=[7])])
def test_out_of_scope(limits):
    with pytest.raises(ValueError, match="fit_study"):
        study([(0, 5, 1, 1)], [(0, 3), (1, 2)], [2], **limits)


def test_eccentric_solids_bracket_first_contact():
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import _turned, _cut
    from cadmcp.learn.step_pair import _common

    result = study([(0, 5, 1, 3.5)], [(0, 3), (1, 2), (6, 2)], [3.25, 3.35],
                   bore_diameter_loss_mm=.1, tip_diameter_gain_mm=.2, initial_gap_loss_mm=.2,
                   max_axis_offset_mm=.1)
    def turn(stations):
        return _turned((0, 0, 0), (1, 0, 0), stations)

    insert = _cut(turn([(0, 4), (6, 4)]), turn([(0, 2.95), (1, 1.95), (6, 1.95)]))
    for row in result["checks"]:
        tip = _turned((row["max_penetration_mm"], .1, 0), (-1, 0, 0), [(0, 1.1), (5, 3.6)])
        assert (_common(insert, tip) > 1e-7) == (row["status"] == "overlap")
