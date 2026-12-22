import math

import pytest

from cadmcp.learn.step_pair import _check_pose, _cross, check_pair, placement


@pytest.mark.parametrize("sign", [1, -1])
def test_two_rim_transform_is_rotation_with_opposing_face_normals(sign):
    floor = dict(axis="x", outward=[0, -1, 0], centers_mm=[[-13, -34, 9.5], [4, -34, 9.5]])
    seat = dict(axis="z", outward=[-1, 0, 0], centers_mm=[[-16, 7, -4], [-16, 7, 13]])
    matrix = placement(floor, seat, sign)
    x, y, z = [row[:3] for row in matrix]
    assert _cross(x, y) == z
    assert [-row[0] for row in matrix] == [0, 1, 0]
    for a, b in zip(floor["centers_mm"], seat["centers_mm"][::sign], strict=True):
        assert [sum(x*y for x, y in zip(row, [*b, 1], strict=True)) for row in matrix] == a


@pytest.mark.parametrize("travel", [0, -1, True, math.inf, math.nan])
def test_invalid_travel_cannot_fall_back_to_projection(travel):
    with pytest.raises(ValueError, match="positive finite"):
        check_pair(b"", 1, b"", 2, travel)


def test_boolean_check_distinguishes_contact_overlap_and_conservative_envelope():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Pnt

    block = BRepPrimAPI_MakeBox(10., 10., 5.).Shape()
    part = BRepPrimAPI_MakeBox(2., 3., 4.).Shape()

    def check(base, item, height):
        pose = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, height]]
        return _check_pose(base, item, pose, [0, 0, 1], 10.)

    contact = check(block, part, 5.)
    assert contact["path_status"] == "no_volume_overlap_detected"
    assert contact["travel_box_mm"][1] == pytest.approx([2, 3, 19])
    overlap = check(block, part, 4.)
    assert overlap["path_status"] == "seated_interference"
    assert overlap["seated_common_mm3"] == pytest.approx(6)
    # The box corner is outside the cylinder throughout the approach.
    corner = BRepPrimAPI_MakeBox(gp_Pnt(1.8, 1.8, 1.), .1, .1, .5).Shape()
    cylinder = BRepPrimAPI_MakeCylinder(2., 3.).Shape()
    conservative = check(corner, cylinder, 0.)
    assert conservative["seated_common_mm3"] == 0
    assert conservative["travel_box_common_mm3"] > 0 and conservative["path_status"] == "review"
    # A real obstacle en route also requires review even with a clear final pose.
    overhead = BRepPrimAPI_MakeBox(gp_Pnt(0., 0., 7.), 1., 1., 1.).Shape()
    assert check(overhead, part, 0.)["path_status"] == "review"
