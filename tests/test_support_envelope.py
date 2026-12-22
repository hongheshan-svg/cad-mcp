import pytest

from cadmcp.support_envelope import SupportCheck, support_envelope


def solve(point, inactive=(), contacts=None):
    contacts = contacts or dict(a=[0, 0], b=[4, 0], c=[4, 2], d=[0, 2])
    req = SupportCheck(contact_basis="fixture", contacts_xy_mm=contacts, cases=[
        dict(name="static", basis="test", downward_n=120, resultant_xy_mm=point, inactive=inactive)])
    report = support_envelope(req)
    assert not report["production_release"] and not report["actual_loads_verified"]
    return report["cases"][0]


def test_indeterminate_rectangle_and_redundant_center():
    case = solve([2, 1])
    assert case["location"] == "inside" and case["min_signed_edge_clearance_mm"] == 1
    assert case["reaction_bounds_n"] == dict.fromkeys("abcd", [0, 60])
    case = solve([2, 1], contacts=dict(a=[0, 0], b=[4, 0], c=[4, 2], d=[0, 2], e=[2, 1]))
    assert "e" not in case["hull"]
    assert case["reaction_bounds_n"]["e"] == [0, 120]


def test_triangle_unique_reactions_after_loss_of_contact():
    case = solve([1, .5], ["c"])
    assert case["reaction_bounds_n"] == dict(a=[60, 60], b=[30, 30], c=[0, 0], d=[30, 30])
    assert solve([2, 1], ["c"])["location"] == "edge"
    case = solve([2.1, 1], ["c"])
    assert case["location"] == "outside" and case["reaction_bounds_n"] == {}
    assert case["min_signed_edge_clearance_mm"] < 0


def test_near_boundary_does_not_round_inside():
    assert solve([4.000000000001, 1])["location"] == "outside"
    assert solve([3.999999999999, 1])["location"] == "inside"
    assert solve([4, 2])["reaction_bounds_n"]["c"] == [120, 120]


def test_general_oblique_polygon_and_collinear_edge_contact():
    points = dict(a=[2, 1], b=[3, 2], c=[4, 3], d=[0, 3])
    case = solve([3, 2], contacts=points)
    assert case["location"] == "edge"
    assert case["reaction_bounds_n"] == dict(a=[0, 60], b=[0, 120], c=[0, 60], d=[0, 0])


@pytest.mark.parametrize("inactive", [["a", "b"], ["a", "a"], ["unknown"], list("abcd")])
def test_invalid_inactive(inactive):
    with pytest.raises(ValueError):
        solve([1, 1], inactive)


@pytest.mark.parametrize("end", [[1, 1], [2, 2], [float("nan"), 0]])
def test_bad_geometry(end):
    with pytest.raises(ValueError):
        solve([1, 1], contacts=dict(a=[0, 0], b=[1, 1], c=end))
