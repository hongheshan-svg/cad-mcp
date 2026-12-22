import math
from types import SimpleNamespace

import pytest

from cadmcp.learn.guide_travel import evaluate_profile
from cadmcp.learn.rail_overlap import overlap_profile
from cadmcp.rail_overlap import strip_extrema


def test_peak_between_rims_of_unequal_holes_and_stationary_intervals():
    holes = [(-3.5, 1), (6, 1.2)]
    result = strip_extrema([-4, 4], [-3, 5], holes, .5, 20)
    peak = result["maximum"]
    assert peak["travel_mm"] == pytest.approx(1.25-.44/3)
    assert peak["overlap_mm3"] > max(row["overlap_mm3"] for row in result["endpoints"])
    assert result["minimum"]["overlap_mm3"] == pytest.approx(20-.5*math.pi*1.2**2)
    constant = strip_extrema([-4, 4], [-.9, .9], [(-4, 1), (4, 1)], .5, 20)
    for k in ("minimum", "maximum", "reference"):
        assert constant[k]["overlap_mm3"] == pytest.approx(20-.5*math.pi)
    with pytest.raises(ValueError, match="separated"):
        strip_extrema([-4, 4], [-3, 3], [(0, 1), (1, 1)], .5, 20)
    repeated = strip_extrema([-4, 4], [-3, 12], [(-3.5, 1), (6, 1), (15.5, 1)], .5, 20)
    assert repeated["peak_candidates_mm"] == pytest.approx([1.25, 10.75])


def parts(*, cavity=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from test_guide_travel import box

    rail = box(-5, 0, -15, 10, 3, 30)
    for z in (-3.5, 6.):
        axis = gp_Ax2(gp_Pnt(0, -1, z), gp_Dir(0, 1, 0))
        rail = BRepAlgoAPI_Cut(rail, BRepPrimAPI_MakeCylinder(axis, 1, 5).Shape()).Shape()
    if cavity:
        rail = BRepAlgoAPI_Cut(rail, box(2., 2.6, 7.5, .5, .2, .5)).Shape()
    return box(-4, 2.5, -4, 8, 2, 8), rail


def test_disk_model_checks_both_solids_and_hidden_cavity():
    from cadmcp.learn.step_pair import _common

    b, r = parts()
    measured = _common(b, r)
    result = overlap_profile(*parts(), [-3, 5], measured)
    assert result["status"] == "profile_and_bores"
    assert result["strip_thickness_mm"] == pytest.approx(.5)
    assert result["extrema"]["maximum"]["travel_mm"] == pytest.approx(1.25)
    assert not result["motion_authorized"] and not result["production_release"]
    for check in result["solid_checks"]:
        assert check["predicted_mm3"] == pytest.approx(check["measured_mm3"])
    for shapes, travel, volume in [(parts(cavity=True), [-3, 5], measured),
                                    (parts(), [-3, 12], measured), (parts(), [-3, 5], measured+.2)]:
        failure = overlap_profile(*shapes, travel, volume)
        assert failure["status"] == "inconclusive" and "extrema" not in failure


def test_reverse_travel_based_on_first_positive_sample():
    request = SimpleNamespace(start_mm=5., stop_mm=.5)
    result = dict(samples=[])
    evaluate_profile(request, result, None, None)
    assert result["profile"]["status"] == "no_positive_sample"
    result["samples"].append(dict(relative_z_mm=5., overlap_mm3=32-.5*math.pi))
    evaluate_profile(request, result, *parts())
    p = result["profile"]
    assert p["origin_z_mm"] == 5. and p["travel_mm"] == [-4.5, 0.]
    assert p["extrema"]["maximum"]["travel_mm"]+p["origin_z_mm"] == pytest.approx(1.25)
