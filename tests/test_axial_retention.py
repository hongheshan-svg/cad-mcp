import math

import pytest

from cadmcp.axial_insertion import InsertionBand
from cadmcp.learn.axial_retention import RESOLUTION, _stage, axial_retention
from cadmcp.learn.hollow_sweep import sweep_solid
from cadmcp.learn.insertion_neighbor import _swept_od
from cadmcp.learn.port_body import _turned

pytest.importorskip("OCP")


def cylinder(a, b, radius=4):
    return _turned((0, 0, 0), (1, 0, 0), [(a, radius), (b, radius)])


def sleeve():
    profile = [InsertionBand(start_mm=-1, end_mm=1, diameter_mm=6)]
    bore = [(-1, 1), (1, 1)]
    return profile, bore, sweep_solid(_swept_od(profile, 0), bore, 0)


@pytest.mark.parametrize("right", [True, False])
def test_open_then_bounded(right):
    host = cylinder(1, 2) if right else cylinder(-2, -1)
    neighbor = cylinder(-2, -1) if right else cylinder(1, 2)
    trial = dict(approach_neighbor="from_high_x" if right else "from_low_x")
    result = axial_retention(*sleeve(), host, neighbor, trial, dict(axial_overlap_mm=2.5))
    side = "minus_x" if right else "plus_x"
    assert result["before_approach"]["status"] == "open_exit"
    # The stop only touches the sleeve end, so it is already clear axially.
    assert result["before_approach"][side] == dict(status="exit_clear", exit_distance_mm=0)
    path = result["at_entry"][side]
    assert path["clear_to_mm"] <= 2.5 <= path["overlap_by_mm"]
    assert path["overlap_by_mm"]-path["clear_to_mm"] <= RESOLUTION
    assert list(path["swept_intersections_mm3"]) == ["neighbor"]
    assert result["seated"]["total_travel_bracket_mm"] == [0, 2*RESOLUTION]
    contact = result["seated"]["end_contact"]
    assert contact["opposed_faces"] and not contact["load_capacity_verified"]
    assert len(contact["patches"]) == 2
    for patch in contact["patches"]:
        assert patch["area_mm2"] == pytest.approx(8 * math.pi)
        assert patch["side"] == (side if patch["obstacle"] == "neighbor" else
                                 "plus_x" if right else "minus_x")
    assert not result["retention_verified"] and not result["production_release"]


def test_initial_overlap_and_clear_through_pin():
    result = _stage(*sleeve(), {"host": cylinder(-3, 3, 1.5)})
    assert result["status"] == "initial_interference" and "minus_x" not in result
    result = _stage(*sleeve(), {"pin": cylinder(-3, 3, .9)})
    assert all(result[side]["status"] == "exit_clear" for side in ("minus_x", "plus_x"))


def test_nearest_thin_obstacle_stops_full_path():
    stage = _stage(*sleeve(), {"near": cylinder(1.63, 1.64), "far": cylinder(5, 7)})
    path = stage["plus_x"]
    assert path["clear_to_mm"] <= .63 <= path["overlap_by_mm"]
    assert list(path["swept_intersections_mm3"]) == ["near"]


@pytest.mark.parametrize("gap,radius", [(0.0005, 3), (0, 1), (0, .8)])
def test_near_stop_or_shared_edge_is_not_face_contact(gap, radius):
    from cadmcp.learn.axial_retention import _contacts

    contact = _contacts(sleeve()[2], {"host": cylinder(1+gap, 2, radius),
                                      "neighbor": cylinder(-2, -1, 2)})
    assert not contact["opposed_faces"]
    only, = contact["patches"]
    assert only["side"] == "minus_x"
    assert only["area_mm2"] == pytest.approx(3 * math.pi)


@pytest.mark.parametrize("offset,common", [(0, 6), (1, 3), (2, 0), (3, 0)])
def test_project_actual_trimmed_faces(offset, common):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.axial_retention import _contacts

    def box(x, y, width):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, 0), 1, width, 3).Shape()

    result = _contacts(box(0, 0, 6), {"host": box(1, offset, 2), "neighbor": box(-1, 0, 2)})
    assert result["opposed_faces"]
    projection = result["projection"]
    assert not projection["compression_verified"]
    assert projection["has_common_projection"] == bool(common)
    pair, = projection["pairs"]
    assert pair["face_spacing_mm"] == pytest.approx(1)
    assert pair["common_mm2"] == pytest.approx(common)
    assert pair["minus_only_mm2"] == pytest.approx(6-common)
    assert pair["plus_only_mm2"] == pytest.approx(6-common)
    assert result["patches"][pair["minus_patch"]]["obstacle"] == "neighbor"


def test_annular_projection_retains_hole_and_different_inner_radii():
    from cadmcp.learn.axial_retention import _contacts

    profile = [InsertionBand(start_mm=-1, end_mm=0, diameter_mm=6)]
    insert = sweep_solid(_swept_od(profile, 0), [(-1, 1), (0, 1)], 0)
    ring = [InsertionBand(start_mm=0, end_mm=1, diameter_mm=8)]
    host = sweep_solid(_swept_od(ring, 0), [(0, 2), (1, 2)], 0)
    result = _contacts(insert, {"host": host, "neighbor": cylinder(-2, -1, 2.5)})
    pair, = result["projection"]["pairs"]
    assert pair["common_mm2"] == pytest.approx(math.pi * (2.5**2-2**2))
    assert pair["minus_only_mm2"] == pytest.approx(math.pi * (2**2-1))
    assert pair["plus_only_mm2"] == pytest.approx(math.pi * (3**2-2.5**2))
