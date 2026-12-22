import pytest
from pydantic import ValidationError

from cadmcp.assembly_compare import StructureCheck, compare_structures
from cadmcp.gateway import server
from cadmcp.occurrence_poses import PoseCheck, check_occurrence_poses
from cadmcp.ir.assembly_resolve import rotate_xyz


def item(path, name, definition=None):
    return dict(path=list(path), name=name, definition=definition or name)


def tree(count, *, prefix=""):
    rows = [item([], "Frame")]
    for i in range(count):
        base = [prefix + str(i)]
        rows.extend([item(base, "Module"), item(base + ["1"], "Bracket"),
                     item(base + ["2"], "Pad"), item(base + ["3"], "Pad")])
    return rows


def compare(native, exchange, **kw):
    return compare_structures(StructureCheck(native=native, exchange=exchange, **kw))


def test_multiple_installations_count_subtree_deltas_only_once():
    s = compare(tree(4), tree(3, prefix="#")[::-1])
    assert s["ok"] and not s["passed"] and s["native_nodes"] == 17 and s["exchange_nodes"] == 13
    assert len(s["branch_changes"]) == 3
    assert all(x["origin"] == ["Frame", "Module"] for x in s["branch_changes"])
    assert [(x["route"][-1], x["delta"], x["inherited"]) for x in s["branch_changes"]] == [
        ("Module", 1, False), ("Bracket", 1, True), ("Pad", 2, True)]
    assert [q["name"] for q in s["leaf_changes"]] == ["Bracket", "Pad"]
    assert s["branch_changes"][-1]["native_units"] == [(2, 4)]
    assert len(s["branch_changes"][-1]["exchange_paths"]) == 6


def test_child_change_is_not_hidden_by_a_change_in_parent_count():
    s = compare(tree(2), tree(1)[:-1])
    pad, = [c for c in s["branch_changes"] if c["route"][-1] == "Pad"]
    assert not pad["inherited"] and pad["delta"] == 3


def test_renumbering_and_explicit_config_alias_preserve_structure():
    x = tree(2, prefix="#")
    for row in x:
        if row["name"] == "Pad":
            row.update(name="Pad_A", definition="#43")
    s = compare(tree(2), x[::-1], aliases={"Pad_A": "Pad"})
    assert s["passed"] and not s["production_release"] and not s["branch_changes"]
    assert not compare(tree(2), x)["passed"]


def test_sibling_swaps_with_equal_totals_and_unit_histograms():
    def populate(left, right):
        return [item([], "Frame"), item("1", "Head"), item("2", "Head"),
                *(item(k+str(i), n) for k, branch in zip("12", [left, right]) for i, n in enumerate(branch))]
    s = compare(populate("AB", "CD"), populate("AC", "BD"))
    assert not s["quantity_changes"] and not s["branch_changes"]
    assert not s["passed"] and s["changed_repeated_groups"] == [["Frame", "Head"]]


def test_move_across_parents_preserves_count_but_fails():
    t = [item([], "Frame"), item("1", "Left"), item("2", "Right")]
    s = compare(t+[item("13", "Pad")], t+[item("23", "Pad")])
    assert not s["passed"] and not s["quantity_changes"]
    assert sorted(r["delta"] for r in s["branch_changes"]) == [-1, 1]


@pytest.mark.parametrize("extra", [item("X", "Pad", "conflicting"), item("X", "Conflict", "Pad"),
                                  item("XY", "Missing"), item("0", "Module"),
                                  item("0A", "Frame"), item("0B", "Module")])
def test_invalid_structure_fails_with_spec_error(extra):
    request = StructureCheck(native=tree(1), exchange=tree(1)+[extra])
    with pytest.raises(ValueError):
        compare_structures(request)
    assert not server.cad_compare_structures(request)["ok"]


def test_invalid_scope_and_lossy_aliases_fail():
    with pytest.raises(ValueError, match="roots"):
        compare(tree(1), [item([], "Wrong"), *tree(1)[1:]])
    with pytest.raises(ValueError, match="aliases"):
        compare(tree(1), tree(1), aliases={"Missing": "Pad"})
    with pytest.raises(ValueError, match="ambiguous"):
        compare(tree(1), tree(1), aliases={"Bracket": "Pad"})


def location(path, x=0., angle=0., name="Pad"):
    m = rotate_xyz(0, 0, angle)
    m[0][3] = x
    return dict(**item(path, name), matrix_mm=m)


def poses(items, native=None, **kw):
    return check_occurrence_poses(PoseCheck(exchange=items, native=native, **kw))


def test_repeated_placements_and_inherited_overlap():
    p = poses([location("1", name="Module"), location("2", name="Module"),
               location("2C", 10.), location("1C", 10.)])
    assert [c["parent_pair_coincident"] for c in p["coincident"]] == [False, True]
    assert not p["passed"] and p["exchange_count"] == 4


def test_exactly_one_match_across_numbering_with_small_roundoff():
    p = poses([location("a", -1e-6), location("b", 2, 90)],
              [location("x", 1e-6), location("y", 2, 90.000001)])
    assert p["passed"] and len(p["matches"]) == 2
    assert not p["production_release"] and p["scope"] == "common_frame_poses"


def test_rotated_or_translated_same_product_cannot_match_and_no_greedy_assignment():
    p = poses([location("a", 0), location("b", 2, 90)],
              [location("x", 1), location("y", 2, 90.001)])
    assert not p["passed"] and len(p["unresolved"]) == 4
    p = poses([location("a", -0.00009), location("b", 0.00009)], [location("x")])
    assert not p["coincident"] and not p["matches"]
    assert {r["reason"] for r in p["unresolved"]} == {"ambiguous"}


def test_same_name_two_overlapping_instances_cannot_satisfy_one_record():
    p = poses([location("a"), location("b")], [location("x")])
    assert len(p["coincident"]) == 1 and not p["matches"] and len(p["unresolved"]) == 3
    assert poses([location("a"), location("b", name="Other")])["passed"]


@pytest.mark.parametrize("value", [True, "0", float("inf"), float("nan")])
def test_non_numeric_or_unbounded_pose(value):
    with pytest.raises(ValidationError):
        poses([location("a", value)])


def test_mirror_invalid_paths_and_duplicate_definitions():
    row = location("a")
    row["matrix_mm"][0][0] = -1
    assert not server.cad_check_occurrence_poses(PoseCheck(exchange=[row]))["ok"]
    for items in ([location("a"), location("a")], [location("")],
                  [location("a"), dict(location("b"), definition="Other")]):
        with pytest.raises(ValueError):
            poses(items)
