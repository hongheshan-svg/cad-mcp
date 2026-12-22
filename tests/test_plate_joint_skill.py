from pathlib import Path
from runpy import run_path

import pytest

check = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_plate_joint.py"))["check"]


def joint(t=5, datum="mid"):
    a = dict(outline_box_mm=[-20, -20, 20, 20], nominal_mm=5, thickness_mm=t, datum=datum,
             transform_mm=[[0, 0, 1, -2.5], [1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 1]],
             void_mm=[], uncertain_mm=[])
    b = dict(a, outline_box_mm=[0, 0, 60, 30], datum="mid", void_mm=[[0, 20, 15, 30]],
             uncertain_mm=[[14, 19, 15, 20]],
             transform_mm=[[1, 0, 0, 0], [0, 0, 1, 17.5], [0, -1, 0, 10], [0, 0, 0, 1]])
    return {"plates": [a, b]}


def test_notch_and_partial_overhang_are_excluded():
    nominal = check(joint())
    assert nominal["state"] == "contact" and nominal["unit"] == "mm2"
    assert nominal["lower"] == nominal["upper"] == 100
    thick = check(joint(6))
    assert thick["state"] == "overlap" and thick["unit"] == "mm3"
    assert thick["lower"] == thick["upper"] == 55
    assert check(joint(6, "+z"))["lower"] == 110
    assert check(joint(6, "+z"))["state"] == "contact"
    assert check(joint(6, "-z"))["lower"] == 110
    assert check(joint(6, "-z"))["state"] == "overlap"
    assert check(joint(4)) == {"state": "apart", "box_gap_mm": .5}


def test_uncertain_patches_count_once_and_cannot_prove_material():
    data = joint(6)
    a, b = data["plates"]
    a["uncertain_mm"] = [[14, 0, 20, 10], [15, 0, 20, 10]]
    assert check(data)["lower"] == 27.5
    b["uncertain_mm"] = [[0, 0, 3, 30]]
    row = check(data)
    assert row["state"] == "review" and row["lower"] == 0 and row["upper"] == 55
    b["void_mm"] = [[0, 0, 3, 30]]
    assert check(data)["upper"] == 0


def test_contact_on_external_notch_face_and_point_review():
    data = joint()
    b = data["plates"][1]
    b["transform_mm"][1][3] = 22.5
    assert check(data)["state"] == "edge_or_point_review"
    b["transform_mm"][1][3] = 17.5
    b["void_mm"] = [[0, 0, 3, 30]]
    assert check(data)["state"] == "review"


@pytest.mark.parametrize("change", [
    {"datum": "front"}, {"thickness_mm": -1}, {"nominal_mm": float("inf")},
    {"uncertain_mm": [[-30, -10, 30, 10]]},
    {"transform_mm": [[0, 0, -1, 0], [1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 1]]},
    {"transform_mm": [[.6, .8, 0, 0], [-.8, .6, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]},
])
def test_bad_evidence_cannot_yield_a_result(change):
    data = joint()
    data["plates"][0].update(change)
    with pytest.raises(ValueError):
        check(data)
