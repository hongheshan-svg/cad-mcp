import math

import pytest

from cadmcp.axial_insertion import InsertionBand
from cadmcp.learn.hollow_sweep import swept_core, sweep_solid
from cadmcp.learn.insertion_neighbor import _swept_od, review_neighbor
from cadmcp.learn.step_pair import _volume


def test_minimum_at_crossing_of_two_window_endpoints():
    # The bore is widest in the middle. The two limiting window edges
    # exchange roles halfway through the swept bulge.
    bore = [(0, 1), (2, 3), (4, 1)]
    assert (3, 2) in swept_core(bore, 2)
    assert (1, 2) in swept_core(bore, -2)
    assert swept_core(bore, 0) == bore


@pytest.mark.parametrize("shift", [-9, -2, -.2, .5, 4, 9])
def test_swept_core_matches_all_local_extrema(shift):
    bore = [(0, 2), (1, 3), (2, 1), (4, 1.5), (5, 1.1)]
    core = swept_core(bore, shift)

    def radius(points, x):
        for (a, r), (b, s) in zip(points, points[1:]):
            if a-1e-10 <= x <= b+1e-10:
                return r+(s-r)*(x-a)/(b-a)
        raise AssertionError(x)

    for i in range(301):
        x = min(0, shift)+(5+abs(shift))*i/300
        a, b = max(0, x-max(0, shift)), min(5, x-min(0, shift))
        expected = min([radius(bore, a), radius(bore, b)]+[r for u, r in bore if a <= u <= b])
        assert radius(core, x) == pytest.approx(expected)


def test_pass_through_pin_and_large_obstruction(monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.learn.port_body import _turned

    profile = [InsertionBand(start_mm=0, end_mm=4, diameter_mm=8)]
    bore = [(0, 2), (4, 2)]
    swept = sweep_solid(_swept_od(profile, -6), bore, -6)
    assert _volume(swept) == pytest.approx(math.pi*120)
    host = _turned((0, 12, 0), (1, 0, 0), [(0, 1), (4, 1)])
    sweep = dict(x_min_mm=0, x_max_mm=4, from_low_x=dict(status="nominal_land_clear_at_min_bore"),
                 from_high_x=dict(status="nominal_interference"))
    for radius, passes in [(1.9, True), (2.1, False)]:
        pin = _turned((0, 0, 0), (1, 0, 0), [(-5, radius), (-2, radius)])
        monkeypatch.setattr("cadmcp.learn.insertion_neighbor._placed_source", lambda *a: (pin, [], "a"*64))
        from types import SimpleNamespace
        src = SimpleNamespace(origin="reference", basis="test")
        report = review_neighbor(profile, sweep, src, b"", hollow=(host, bore))
        assert report["from_low_x"]["envelope_false_positive"] == passes
        assert bool(report["insert_last_candidates"]) == passes
        assert report["from_low_x"]["swept_hollow_overlap_mm3"] == pytest.approx(
            math.pi*3*max(0, radius**2-4))
        assert not report["production_release"]
