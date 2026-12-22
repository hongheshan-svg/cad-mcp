"""An independent list must survive omissions and consistently wrong copies."""
import pytest
from pydantic import ValidationError

from cadmcp.learn.step_review import review_rigid_groups
from cadmcp.step_group_manifest import StepGroupManifest
from test_step_group_absolute import _registration
from test_step_rigid_groups import _groups, _stations


def _check(data, manifest=None, *, absolute=True):
    return review_rigid_groups(data, _groups(), reference="left", anchor="pin",
                               expected_poses=_registration() if absolute else None, manifest=manifest)


def _baseline(count=2):
    return dict(group_count=count, group_ids=["left", "right", "third"][:count],
                role_products=dict(pin="pin", a="pin", b="pin"), product_counts=dict(pin=count*3, skeleton=1))


def test_entire_station_missing_from_step_group_table_and_pose_plan():
    raw = _stations()
    unpinned = _check(raw)
    assert unpinned["passed"] and "manifest_check" not in unpinned
    result = _check(raw, StepGroupManifest(**_baseline(3)))
    assert not result["passed"] and not result["coverage_complete"]
    check = result["manifest_check"]
    assert check["missing_groups"] == ["third"] and not check["unexpected_groups"]
    assert check["product_deltas"] == [dict(product="pin", expected=9, actual=6, delta=-3)]
    assert "group_count_mismatch" in check["issues"] and result["absolute_failed"] == 0


def test_product_count_includes_independent_skeleton_and_repeated_nested_usages():
    raw = _stations()
    result = _check(raw, _baseline())
    check = result["manifest_check"]
    assert result["passed"] and check["passed"] and check["brep_checked"] == 0
    assert check["product_counts"] == {"pin": 6, "skeleton": 1}
    assert check["unassigned_product_counts"] == {"skeleton": 1}
    assert not check["geometry_verified"] and not result["native_verified"]
    limited = _check(raw, {"group_count": 2})
    assert limited["manifest_check"]["issues"] == ["unassigned_products"]
    assert not limited["passed"]
    substituted = _check(raw.replace(b"'skeleton'", b"'unknown'"), _baseline())
    assert not substituted["passed"]
    assert {r["product"]: r["delta"] for r in substituted["manifest_check"]["product_deltas"]} == {
        "skeleton": -1, "unknown": 1}


def test_correct_total_cannot_hide_unregistered_copies_of_the_same_definition():
    groups = _groups()
    for roles in groups.values():
        roles.pop("b")
    plan = StepGroupManifest(group_count=2, product_counts={"pin": 6, "skeleton": 1})
    report = review_rigid_groups(_stations(), groups, reference="left", anchor="pin", manifest=plan)
    check = report["manifest_check"]
    assert report["failed"] == 0 and not report["passed"] and not report["coverage_complete"]
    assert not check["product_deltas"] and check["issues"] == ["unassigned_same_definitions"]
    assert sorted(report["unassigned_same_definitions"]) == [["left", "b"], ["right", "b"]]


def test_role_product_and_name_change_even_without_absolute_registration():
    plan = _baseline()
    plan.pop("product_counts")
    plan["role_products"]["a"] = "different"
    plan["role_products"]["c"] = plan["role_products"].pop("b")
    plan["group_ids"] = ["left", "other"]
    result = _check(_stations(), plan, absolute=False)
    check = result["manifest_check"]
    assert not result["passed"] and result["failed"] == 2
    assert check["missing_roles"] == ["c"] and check["unexpected_roles"] == ["b"]
    assert check["missing_groups"] == ["other"] and check["unexpected_groups"] == ["right"]
    assert check["role_product_mismatches"] == 2
    assert all(r["roles"]["a"]["issues"] == ["manifest_product_mismatch"] for r in result["groups"].values())


def test_changed_shared_definition_is_not_an_independent_reference():
    old = _stations()
    plan = _baseline()
    digest = _check(old)["groups"]["left"]["roles"]["a"]["brep_sha256"]
    plan["role_brep_sha256"] = {"a": digest.upper()}
    renumbered = old.replace(b"#202", b"#502")
    assert _check(renumbered, plan)["passed"]
    changed = old.replace(b"(1.,2.,3.)", b"(2.,1.,3.)")
    assert _check(changed)["passed"]
    report = _check(changed, plan)
    assert not report["passed"] and not report["geometry_verified"]
    assert report["manifest_check"]["brep_checked"] == report["manifest_check"]["brep_mismatches"] == 2
    assert report["groups"]["left"]["roles"]["a"]["issues"] == ["manifest_brep_mismatch"]


@pytest.mark.parametrize("patch", [
    {"group_count": True}, {"group_count": 2.5}, {"group_ids": ["left", "left"]},
    {"group_ids": ["left", "right", "third"]}, {"product_counts": {"pin": 5}},
    {"product_counts": {"pin": 6, "skeleton": False}}, {"role_brep_sha256": {"x": "a"*64}},
    {"role_brep_sha256": {"pin": "not a digest"}},
])
def test_inconsistent_manifest_is_rejected(patch):
    with pytest.raises(ValidationError):
        StepGroupManifest(**(_baseline() | patch))
