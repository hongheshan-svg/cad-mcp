"""Absolute registration of repeated stations, independent of the measured reference."""
import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.step_review import review_rigid_groups, review_step
from cadmcp.learn.step_rigid_groups import compare_groups
from test_step_rigid_groups import _groups, _stations


def _registration():
    return {
        "left": {role: matmul(translate(10., y, 4.), rotate_xyz(0, 0, 90))
                 for role, y in (("pin", 2), ("a", 3), ("b", 19))},
        "right": {role: translate(x, 0., 4.) for role, x in (("pin", -8), ("a", -7), ("b", 9))},
    }


@pytest.fixture
def stations(tmp_path):
    file = tmp_path/"stations.stp"
    file.write_bytes(_stations())
    return file


def test_uniform_offset_is_invisible_to_relative_checks(stations):
    kw = dict(reference="left", anchor="pin")
    plan = _registration()
    good = review_rigid_groups(stations, _groups(), expected_poses=plan, **kw)
    assert good["passed"] and good["absolute_checked"] and good["absolute_failed"] == 0
    data = _stations().replace(b"(10., 0., 0.)", b"(10.25, 0., 0.)").replace(b"-1.E1", b"-9.75")
    stations.write_bytes(data)
    relative = review_rigid_groups(stations, _groups(), **kw)
    assert relative["passed"] and not relative["absolute_checked"]
    report = review_rigid_groups(stations, _groups(), expected_poses=plan, **kw)
    assert not report["passed"] and report["failed"] == report["absolute_failed"] == 6
    for group in report["groups"].values():
        for row in group["roles"].values():
            assert row["issues"] == ["unexpected_absolute_pose"]
            assert row["absolute_delta_mm"] == pytest.approx([.25, 0., 0.])
            assert row["absolute_distance_mm"] == pytest.approx(.25)


@pytest.mark.parametrize("case,count", [("whole", 6), ("reference", 3), ("orientation", 1)])
def test_reference_and_direction_also_require_absolute_evidence(stations, case, count):
    review = review_step(stations, poses=True)
    for row in review["occurrence_identity"]["leaves"]:
        if case == "whole":
            row["matrix_mm"] = matmul(rotate_xyz(0, 0, 90), row["matrix_mm"])
        elif case == "reference" and row["identifiers"][0] == "left":
            row["matrix_mm"] = matmul(translate(0, 0, -.2), row["matrix_mm"])
        elif case == "orientation" and row["identifiers"] == ["right", "a"]:
            row["matrix_mm"] = matmul(row["matrix_mm"], rotate_xyz(0, 0, 180))
    result = compare_groups(review, _groups(), reference="left", anchor="pin", expected_poses=_registration())
    assert not result["passed"] and result["absolute_failed"] == count
    if case == "orientation":
        member = result["groups"]["right"]["roles"]["a"]
        assert member["absolute_angle_deg"] == pytest.approx(180.)
        assert member["absolute_distance_mm"] == pytest.approx(0.)
        assert result["failed"] == 1


@pytest.mark.parametrize("case", ["missing_group", "missing_role", "extra_group", "reflection", "nan", "affine", "none"])
def test_registration_must_be_complete_and_rigid(stations, case):
    expected = _registration()
    if case == "missing_group":
        del expected["left"]
    elif case == "missing_role":
        del expected["right"]["a"]
    elif case == "extra_group":
        expected["absent"] = expected["left"]
    elif case == "reflection":
        expected["right"]["a"][0][0] = -1
    elif case == "nan":
        expected["right"]["a"][1][3] = float("nan")
    elif case == "affine":
        expected["left"]["pin"][3][3] = 2.
    else:
        expected["left"]["pin"] = None
    with pytest.raises(ValueError):
        review_rigid_groups(stations, _groups(), reference="left", anchor="pin", expected_poses=expected)


def test_joint_omission_from_both_inputs_cannot_claim_full_coverage(stations):
    groups, expected = _groups(), _registration()
    for group in groups:
        del groups[group]["b"], expected[group]["b"]
    result = review_rigid_groups(stations, groups, reference="left", anchor="pin", expected_poses=expected)
    assert not result["passed"] and not result["coverage_complete"]
    assert len(result["unassigned_same_definitions"]) == 2


def test_preloaded_step_reuses_same_checks_and_limits(stations, monkeypatch):
    from cadmcp.learn import step_review

    kw = dict(reference="left", anchor="pin", expected_poses=_registration())
    data = stations.read_bytes()
    assert review_rigid_groups(data, _groups(), **kw) == review_rigid_groups(stations, _groups(), **kw)
    assert review_step(data) == review_step(stations)
    monkeypatch.setattr(step_review, "MAX_STEP_BYTES", len(data)-1)
    with pytest.raises(ValueError, match="too large"):
        review_rigid_groups(data, _groups(), **kw)


def test_absolute_positions_preserve_same_part_exchange_evidence(stations):
    groups = _groups()
    right = groups["right"]
    right["a"], right["b"] = right["b"], right["a"]
    report = review_rigid_groups(stations, groups, reference="left", anchor="pin", expected_poses=_registration())
    assert not report["passed"] and report["failed"] == report["absolute_failed"] == 2
    pair = report["groups"]["right"]["roles"]
    assert pair["a"]["exchange_candidate"] == "b" and pair["b"]["exchange_candidate"] == "a"
