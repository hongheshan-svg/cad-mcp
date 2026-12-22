import math
from pathlib import Path
from runpy import run_path

import pytest


check = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_door_swing.py"))["check"]


def door(name, pin, span, direction, angle=90, *, side=False):
    def axes(x, y, z):
        return [z, y, x] if side else [x, y, z]

    lo, hi = sorted([pin + direction * 6, pin + direction * span])
    return dict(instance=name, outward="+x" if side else "+z", opening_deg=angle,
                pins=[dict(center_mm=axes(pin, y, 0), axis=[0, sign, 0]) for y, sign in [(955, 1), (165, -1)]],
                bounds_mm=[axes(lo, 0, -27), axes(hi, 1130, -9)])


def fixture():
    return dict(leaves=[door("left", 1200, 563, 1, side=True), door("right", 2329.5, 563, -1, side=True)],
                opposing_pairs=[["right", "left"]])


def test_initial_motion_and_sign_reversal():
    data = fixture()
    for normal in ["+x", "-x"]:
        assert data["leaves"][0]["outward"] == normal
        result = check(data)
        pair, = result["pairs"]
        assert pair["closed_gap_mm"] == 3.5
        assert pair["minimum_projected_gap_mm"] == pytest.approx(1129.5 - 2*math.hypot(563, 27))
        assert pair["state"] == "separated"
        for leaf in result["leaves"]:
            assert leaf["peak_deg"] == pytest.approx(math.degrees(math.atan(27/563)))
            assert leaf["pin_spacing_mm"] == 790
            assert leaf["outward_beyond_closed_mm"] == pytest.approx(572)
        for leaf in data["leaves"]:
            leaf["outward"] = "-x"
            leaf["bounds_mm"][0][0], leaf["bounds_mm"][1][0] = 9, 27


def test_asymmetric_limits_and_one_unpaired_leaf():
    data = dict(leaves=[door("a", 0, 392, 1, 1), door("b", 788.5, 392, -1, 0),
                        door("single", -840, 448, 1)], opposing_pairs=[["a", "b"]])
    result = check(data)
    assert result["unpaired"] == ["single"]
    pair, = result["pairs"]
    assert pair["closed_gap_mm"] == 4.5
    assert result["leaves"][0]["peak_deg"] == pytest.approx(1)
    assert result["leaves"][1]["extra_reach_mm"] == 0
    t = math.radians(1)
    assert pair["minimum_projected_gap_mm"] == pytest.approx(788.5 - 392 * (1 + math.cos(t)) - 27 * math.sin(t))
    data["leaves"][0]["opening_deg"] = data["leaves"][1]["opening_deg"] = 90
    assert check(data)["pairs"][0]["minimum_projected_gap_mm"] == pytest.approx(788.5 - 2*math.hypot(392, 27))


def test_clear_at_closure_but_projection_overlap_requires_review():
    data = dict(leaves=[door("a", 0, 563, 1), door("b", 1126.75, 563, -1)], opposing_pairs=[["a", "b"]])
    pair, = check(data)["pairs"]
    assert pair["closed_gap_mm"] == .75
    assert pair["minimum_projected_gap_mm"] < 0 and pair["state"] == "review"


@pytest.mark.parametrize("invalid", [-1, 91, float("nan"), True])
def test_angle_domain(invalid):
    data = fixture()
    data["leaves"][0]["opening_deg"] = invalid
    with pytest.raises(ValueError):
        check(data)


@pytest.mark.parametrize("problem", ["offset", "tilt", "depth", "unrelated", "duplicate", "pair", "height"])
def test_bad_references(problem):
    data = fixture()
    left, right = data["leaves"]
    if problem == "offset":
        left["pins"][0]["center_mm"][0] += .1
    elif problem == "tilt":
        left["pins"][1]["axis"] = [1, 0, 0]
    elif problem == "depth":
        left["outward"] = "-x"
    elif problem == "unrelated":
        data["leaves"][1] = door("right", 2329.5, 563, -1)
    elif problem == "duplicate":
        left["instance"] = "right"
    elif problem == "pair":
        data["opposing_pairs"].append(["left", "right"])
    else:
        right["pins"][1]["center_mm"][1] = 955
    with pytest.raises(ValueError):
        check(data)
