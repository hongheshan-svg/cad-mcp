from types import SimpleNamespace

import pytest

from cadmcp.learn.rest_travel import BeforeClampSample, ClampTravel, classify_sample, stroke_window


def test_common_lift_uses_worst_station_at_each_end():
    request = dict(basis="test", strokes_mm=[8, 10, 12], lift_error_mm=.2, loading_gap_mm=2,
                   overhead_z_mm=30, fixed_gap_mm=1, keepouts=[])
    trial = SimpleNamespace(travel=ClampTravel(**request), web_thickness_mm=6, tip_diameter_mm=6,
                            stock_edge_mm=4, position_error_mm=.1)
    contacts = [dict(top_mm=8, z_mm=2, model="a", occurrence="x"),
                dict(top_mm=6, z_mm=4, model="b", occurrence="y")]
    win = stroke_window(trial, contacts, 9, -1, 8)
    assert win["minimum_lift_mm"] == pytest.approx(8.2)
    assert win["ceiling_limit_mm"] == pytest.approx(10.8)
    assert win["selected_mm"] == 10
    # A gap of 1.05 mm to the tip becomes 0.95 mm after horizontal uncertainty.
    obstacle = dict(name="block", low_mm=[13.05, -1, 2], high_mm=[14, 0, 3])
    trial.travel = ClampTravel(**dict(request, keepouts=[obstacle]))
    win = stroke_window(trial, contacts, 9, -1, 8)
    assert win["selected_mm"] is None
    nearest = win["options"][1]["nearest"]
    assert nearest["part"] == "right" and nearest["gap_mm"] == pytest.approx(.95)
    assert nearest["occurrence"] == "x"
    for invalid in (dict(keepouts=[obstacle]*2), dict(keepouts=[dict(obstacle, high_mm=[10, 0, 3])]),
                    dict(strokes_mm=[0]), dict(loading_gap_mm=float("inf")), dict(lift_error_mm=-.01)):
        with pytest.raises(ValueError):
            ClampTravel(**{**request, **invalid})


@pytest.mark.parametrize("override, expected", [
    ({}, "forward_candidate"),
    (dict(heights_mm=[0, .1]), "reverse_candidate"),
    (dict(heights_mm=[.2, .1]), "indeterminate"),
    (dict(heights_mm=[.3, 0]), "indeterminate"),
    (dict(heights_mm=[.3, 0], occurrence="second"), "forward_candidate"),
    (dict(heights_mm=[None, 0]), "missing_channel"),
    (dict(ports_xy_mm=[[1, 2], [-1, -2]]), "port_mismatch"),
    (dict(phase="under_load"), "wrong_phase"),
    (dict(phase="unknown"), "wrong_phase"),
    (dict(seated=False), "unseated"),
    (dict(model="unknown"), "unbound"),
    (dict(occurrence="unknown"), "unbound"),
])
def test_check_absolute_readings_before_clamp(override, expected):
    ports = [[-1, -2], [1, 2]]
    pair = dict(points_xy_mm=ports, depth_mm=[.1, .3])
    item = dict(task=dict(model="seat", alternatives=["first", "second"],
                          direction=dict(height_error_per_channel_mm=.02)),
                direction=dict(method="measurement_trial", measurement=dict(selected=pair)))
    fields = dict(name="sample", model="seat", occurrence="first", phase="before_contact",
                  seated=True, ports_xy_mm=ports, heights_mm=[.1, 0])
    sample = BeforeClampSample(**{**fields, **override})
    assert classify_sample(item, sample) == expected
    assert classify_sample(dict(item, direction={}), BeforeClampSample(**fields)) == "no_port_pair"
    with pytest.raises(ValueError):
        BeforeClampSample(**dict(fields, seated="yes"))
