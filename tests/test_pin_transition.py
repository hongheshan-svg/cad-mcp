from types import SimpleNamespace as NS

import pytest

from cadmcp.pin_lead import LeadStop
from cadmcp.pin_transition import command


def setup():
    axes = dict(hard_stop_mm=.36, guide_overlap_mm=3.6, min_overlap_mm=3.2, spring_travel_mm=.29, lost_mm=.018)
    stop = LeadStop(basis="trial", depth_mm=.66, depth_error_mm=.035, tracking_error_mm=.0025,
                    y_minus=axes, y_plus=axes, z_minus=axes, z_plus=axes)
    control = NS(mode="controlled", range_mm=.25, residual_mm=.002)
    spec = NS(pin_lead=NS(stop=stop, free_depth_mm=.6, entry_offset_mm=.2),
              pin_entry=NS(centering=control, travel_tilt_deg=.01))
    lead = dict(rows=[dict(free_depth_mm=.83)], eligible=[0])
    entry = dict(grip_lever_mm=37.4, target_yz_mm=[.001, -.002], incoming_mm=.020)
    return spec, lead, entry, dict(center_error_mm=.020)


def test_travel_covers_initial_approach_target_and_uncertainties():
    s, *args = setup()
    r = command(s, *args)
    assert not r["issues"] and not r["movement_authorized"]
    assert .213 < r["travel_required_mm"] < .214
    assert r["limits"]["z_minus"]["required_mm"]-r["limits"]["z_plus"]["required_mm"] == pytest.approx(.004)
    assert all(v["limiting"] == "spring" for v in r["limits"].values())
    s.pin_entry.centering.range_mm = .05
    case = command(s, *args)
    assert "dwell_travel" in case["issues"]
    assert .036 < case["travel_only_tip_limit_mm"] < .037
    s.pin_lead.entry_offset_mm = case["travel_only_tip_limit_mm"]
    assert "dwell_travel" in command(s, *args)["issues"]
    s.pin_lead.entry_offset_mm = .03
    assert not command(s, *args)["issues"]
    s.pin_lead.entry_offset_mm = .02
    assert "tip_error_understated" in command(s, *args)["issues"]


@pytest.mark.parametrize("axis", ["y_minus", "y_plus", "z_minus", "z_plus"])
@pytest.mark.parametrize("field,limit", [("hard_stop_mm", .20), ("guide_overlap_mm", 3.3),
                                          ("spring_travel_mm", .21), ("lost_mm", .19)])
def test_one_short_direction_blocks_even_with_full_controller_range(axis, field, limit):
    s, *args = setup()
    setattr(getattr(s.pin_lead.stop, axis), field, limit)
    assert command(s, *args)["issues"] == ["dwell_"+axis]


def test_dwell_must_be_controlled_and_within_capture_interval():
    s, *args = setup()
    s.pin_entry.centering.mode = "passive"
    s.pin_entry.centering.residual_mm = None
    s.pin_lead.stop.depth_error_mm = .2
    assert set(command(s, *args)["issues"]) == {"controlled_dwell_required", "dwell_before_capture",
                                                 "dwell_too_deep"}
    with pytest.raises(ValueError):
        LeadStop.model_validate(dict(s.pin_lead.stop.model_dump(), depth_mm=.19))


def test_outside_sweep_includes_contact_and_excludes_pin():
    pytest.importorskip("OCP")
    from cadmcp.learn.pin_transition import _obstacles
    from cadmcp.learn.slot_bridge import _box

    probe = _box(-2., 2., -1., 1., -1., 1.)
    models = dict(axle=probe, plate=_box(2., 3., 0., 1., 0., 1.),
                  stop=_box(1., 2., 0., 1., 0., 1.), clear=_box(2.01, 3., 0., 1., 0., 1.))
    assert _obstacles(models, {"arm": probe}) == {"arm": ["plate", "stop"]}

def test_stop_depth_prunes_short_leads_before_ranking():
    from test_pin_lead import OLD, fixture
    from cadmcp.pin_lead import compare_leads

    stop = setup()[0].pin_lead.stop
    stop.depth_mm = .84
    s = fixture(lengths_mm=[1.1, 1.6, 2.2], tips_mm=[8.5], stop=stop)

    result = compare_leads(s, OLD, s.tools[0])
    assert "dwell_too_deep" in result["rows"][0]["issues"]
    assert "remaining_land" in result["rows"][2]["issues"]
    assert result["eligible"] == [1]
