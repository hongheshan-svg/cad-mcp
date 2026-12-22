"""Registration tolerance cannot substitute for the remaining seal land."""
import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.pickup_surface import check_surface
from cadmcp.pickup_surface import PickupSurface
from test_guide_travel import box
from test_pickup_surface import request

pytest.importorskip("OCP")


def _query(half):
    q = request(0)
    for cup, x in zip(q["destination"]["cups"], (-half, half)):
        cup["cup_world_mm"] = translate(x, 0, 0)
        cup["product_local_mm"] = [x, 0, 0]
    return q


def test_each_original_station_pitch_controls_margin_at_its_own_edge():
    out = check_surface(PickupSurface(**_query(6.004)), {"cap": box(-7.102, -3, -4, 14.204, 3, 8)})
    original, trial = out["trials"][:2]
    assert original["source"][1]["margin_mm"] == pytest.approx(.002)
    assert original["destination"][1]["margin_mm"] == pytest.approx(-.002)
    assert not original["geometry_candidate"] and out["closest_candidate_index"] == 1
    assert trial["geometry_candidate"] and trial["source"] == trial["destination"]


def test_destination_contact_at_inner_recess_also_fails_sampled_ring():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    q = _query(6.004)
    q["radial_reserve_mm"] = 0.
    shape = BRepAlgoAPI_Cut(box(-10, -3, -4, 20, 3, 8), box(7.002, -.2, -.25, .5, 1, .5)).Shape()
    row = check_surface(PickupSurface(**q), {"cap": shape})["trials"][0]
    assert row["source_ring"][1]["max_gap_mm"] == pytest.approx(0.)
    assert row["destination_ring"][1]["max_gap_mm"] == pytest.approx(.2)
    assert not row["geometry_candidate"]


def test_shorter_destination_pitch_governs_original_seat_web():
    q = _query(5.996)
    q["min_web_mm"] = 9.995
    row = check_surface(PickupSurface(**q), {"cap": box(-10, -3, -4, 20, 3, 8)})["trials"][0]
    assert row["web_mm"] == pytest.approx(9.992)
    assert not row["geometry_candidate"]


def test_lateral_lip_registration_residual_consumes_land_next_to_inner_wire():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    q = request(0)
    q["destination"]["cups"][1]["cup_world_mm"] = translate(6, 0, .005)
    shape = BRepAlgoAPI_Cut(box(-10, -3, -4, 20, 3, 8), box(5.5, -.2, 1.102, 1, 1, .5)).Shape()
    row = check_surface(PickupSurface(**q), {"cap": shape})["trials"][0]
    assert row["source"][1]["supported"] and not row["destination"][1]["supported"]
    assert row["destination"][1]["margin_mm"] == pytest.approx(-.003)
    assert not row["geometry_candidate"]
