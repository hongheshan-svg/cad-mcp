"""Mixed differences must remain visible even when scalar mass measurements disagree."""
import math

import pytest

from cadmcp.learn import step_change as sc
from cadmcp.learn.step_edge_balance import mixed_balance
from test_guide_travel import box

pytest.importorskip("OCP")


def test_equal_shallow_seats_on_opposite_ends_of_a_round_bar_are_not_interchangeable():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.step_access import _cylinder

    blank = _cylinder((0, 0, 0), (1, 0, 0), 7.5, -16, 16)

    def seat(x):
        tool = _cylinder((x, 0, 0), (0, 0, 1), 4, -8.5, -6.4)
        return sc._solid(BRepAlgoAPI_Cut(blank, tool).Shape())

    report = sc._difference(seat(-5), seat(5))
    assert not report["same_solid"]
    assert report["volume_delta_mm3"] == pytest.approx(0., abs=1e-5)
    gained, = report["added"]["regions"]
    lost, = report["removed"]["regions"]
    assert gained["volume_mm3"] == pytest.approx(lost["volume_mm3"], abs=1e-5)
    assert gained["bounds_mm"][1][0] < 0 < lost["bounds_mm"][0][0]


@pytest.mark.parametrize("size", [10, 11])
def test_mixed_difference_retains_both_regions_despite_trim_drift(monkeypatch, size):
    before = box(0, 0, 0, 10, 4, 3)
    after = box(1, 0, 0, size, 4, 3)
    original = sc._volume
    monkeypatch.setattr(sc, "_volume", lambda s: original(s) + (.001 if s is before else 0.))
    report = sc._difference(before, after)
    assert not report["same_solid"]
    assert report["added"]["count"] == report["removed"]["count"] == 1
    assert report["removed"]["volume_mm3"] == pytest.approx(12.)
    assert report["added"]["volume_mm3"] == pytest.approx(12.*(size-9))
    assert report["volume_delta_mm3"] == pytest.approx(12.*(size-10), abs=1e-7)
    assert report["balance"]["method"] == "shared_3d_edges"
    assert report["balance"]["spread_mm3"] < 1e-5


def test_wrong_partition_or_projection_blocks_mixed_balance():
    a, b = box(0, 0, 0, 10, 4, 3), box(1, 0, 0, 10, 4, 3)
    shared = box(1, 0, 0, 9, 4, 3)
    loss, gain = [box(0, 0, 0, 1, 4, 3)], [box(10, 0, 0, 1, 4, 3)]
    with pytest.raises(ValueError, match="partition"):
        mixed_balance(a, b, shared, loss, [box(10, 0, 0, 1.01, 4, 3)], sc._projected_mass)

    def drift(shape, plane):
        bias = .001 if shape is a and plane.Axis().Direction().Y() > .9 else 0.
        return sc._projected_mass(shape, plane) + bias

    with pytest.raises(ValueError, match="mixed material"):
        mixed_balance(a, b, shared, loss, gain, drift)


def test_conical_and_cylindrical_surfaces_use_their_oriented_trims():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_edge_balance import _mass

    for solid, expected in [(BRepPrimAPI_MakeCone(3., 0., 7.).Solid(), math.pi*21),
                            (BRepPrimAPI_MakeCylinder(2., 4.).Solid(), math.pi*16)]:
        for origin in (gp_Pnt(0., 0., 0.), gp_Pnt(14., 5., -1.)):
            assert _mass(solid, origin, 30, [100]) == pytest.approx(expected, abs=1e-8)
