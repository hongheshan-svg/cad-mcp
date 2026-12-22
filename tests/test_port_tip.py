import pytest

from cadmcp.port_body import Port
from cadmcp.port_installation import PortInstallation, screen_installation


def check(*, side="+X", radial=.5, end=.5, span=5, threshold=0, offset=0, travel=(0, 3),
          bands=((4, 6),), other=False, port="P", start=11, obstacle="sample"):
    box = [start, start+10, -5, 5, -5, 5]
    if side == "-X":
        box[:2] = [-start-10, -start]
        travel = [-travel[1], -travel[0]]
    fixed = dict(sample=box)
    if other:
        fixed["block"] = box
    install = PortInstallation.model_validate(dict(
        basis="trial", travel_x_mm=travel, clearance_mm=threshold,
        fitting_box_mm=[-1, 1, -1, 1, -9, -4], stationary_mm=fixed,
        axial_tip=dict(obstacle=obstacle, basis="outer profile", port=port, max_offset_mm=offset,
                       segments=[dict(length_mm=span, start_radius_mm=radial, end_radius_mm=end)])))
    p = Port.model_validate(dict(side=side, name="P", point_deg=118,
                                bands=[dict(diameter_mm=d, length_mm=h) for d, h in bands]))
    return screen_installation(install, 20, 10, "-Z", 4, 4, 0, ports=[p])


@pytest.mark.parametrize("side", ["+X", "-X"])
def test_axial_sweep_resolves_only_supported_pair(side):
    r = check(side=side)
    assert r["passed"] and r["nearest"]["body"]["min_box_gap_mm"] == 0
    assert r["axial_tip"]["gap_lower_bound_mm"] == 1.5
    assert r["axial_tip"]["insertion_mm"] == [-1, 2]
    r = check(side=side, other=True)
    assert not r["passed"] and [x["obstacle"] for x in r["review"]] == ["block"]


def test_conical_tip_interior_closest_point_to_lip():
    # At u=2 the tip radius is 1.5. Project (2,2) onto r=.5+.5*u.
    r = check(end=3)["axial_tip"]
    assert r["from_tip_mm"] == pytest.approx(2.2)
    assert r["gap_lower_bound_mm"] == pytest.approx(.2**.5)
    assert not check(end=3, threshold=.45)["passed"]


def test_offset_clearance_contact_unknown_tail_and_shoulder():
    assert check(offset=.5, threshold=.9999)["passed"]
    assert not check(offset=.5, threshold=1)["passed"]
    assert not check(offset=1.5)["passed"]
    t = check(span=2)["axial_tip"]
    assert t["limiting_region"] == "unknown_tail" and not t["passed"]
    t = check(bands=((4, 1.9), (.9, 3)))["axial_tip"]
    assert not t["passed"] and t["band_index"] == 1
    t = check(bands=((4, 2.1),))["axial_tip"]
    assert t["limiting_region"] == "bottom" and t["gap_lower_bound_mm"] == .1


def test_middle_of_sweep_can_block_even_if_both_ends_clear():
    # A short shoulder is narrower than the tip, with wider bands on both sides.
    kwargs = dict(bands=((4, 1), (.8, .2), (4, 4)), end=.1, span=5)
    assert check(travel=(0, 0), **kwargs)["passed"]
    assert check(travel=(4, 4), **kwargs)["passed"]
    assert not check(travel=(0, 4), **kwargs)["passed"]


@pytest.mark.parametrize("changes", [dict(port="absent"), dict(span=11), dict(obstacle="missing"),
                                    dict(radial=0, end=0), dict(bands=((4, 21),))])
def test_rejects_unusable_tip_evidence(changes):
    with pytest.raises(ValueError):
        check(**changes)
