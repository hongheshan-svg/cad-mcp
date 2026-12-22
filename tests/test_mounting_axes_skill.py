import runpy
from pathlib import Path

import pytest

check = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "skills/mechanical-drawing/scripts/check_mounting_axes.py"
))["check"]


def interface(xs, holes):
    def points(values):
        return [{"id": str(i), "xy_mm": [x, 3]} for i, x in enumerate(values)]
    return {"epsilon_mm": 0.125, "hardware": points(xs), "holes": points(holes)}


def test_pair_by_position_including_threshold_not_order_or_count():
    report = check(interface([5, 7, 9], [7, 5.125, 10]))
    assert report["paired"] == 2 and report["review"] == 1
    assert report["axes"][0] == {"id": "0", "candidates": ["1"], "status": "paired", "offset_mm": 0.125}
    assert report["axes"][2]["status"] == "unmatched"
    assert report["unpaired_holes"] == ["2"]


@pytest.mark.parametrize("hardware,holes", [([0], [0, 0]), ([0, 0], [0]), ([0, 0.1], [0, 0.2])])
def test_no_double_count_or_arbitrary_assignment(hardware, holes):
    result = check(interface(hardware, holes))
    assert all(r["status"] == "ambiguous" for r in result["axes"])
    assert result["paired"] == 0
    assert len(result["unpaired_holes"]) == len(holes)


def test_side_frame_keeps_hinge_sites_for_review():
    data = interface([184, 256], [256, 184])
    data["hardware"].extend({"id": f"h{i}", "xy_mm": [-310, y]}
                            for i, y in enumerate([47, 95, 508, 556]))
    assert check(data)["review"] == 4
    assert check(interface([4], []))["review"] == 1


@pytest.mark.parametrize("bad", [
    {"epsilon_mm": -1}, {"epsilon_mm": True}, {"epsilon_mm": float("inf")},
    {"hardware": []}, {"hardware": None}, {"holes": [{"id": "x", "xy_mm": [0]}]},
    {"holes": [{"id": "x", "xy_mm": [0, float("nan")]}]},
    {"holes": [{"id": "x", "xy_mm": [0, 1]}] * 2},
])
def test_invalid_input(bad):
    with pytest.raises(ValueError):
        check(interface([1], [1]) | bad)
