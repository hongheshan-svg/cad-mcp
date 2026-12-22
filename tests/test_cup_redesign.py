import base64
import hashlib

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.pickup_surface import check_surface
from cadmcp.pickup_surface import PickupSurface
from test_guide_travel import box
from test_pickup_vacuum import spec


def inputs():
    data = spec()
    place = translate(0, 0, 0)
    data["seat_trial"] = dict(seat=dict(data["products"]["cap"], native_sha256="3"*64, sha256="4"*64),
                              source_world_mm=place, destination_world_mm=place)
    front = dict(maker="test", part_number="cup", source="catalog", male_thread="M3", projection_mm=3,
                 projection_error_mm=.2, lost_thread_mm=.6, min_engagement_mm=2, wrench_flats_mm=5,
                 tool_radius_mm=4)
    option = dict(front=front, nominal_lip_mm=4, max_lip_mm=4.7, height_mm=5.5, theoretical_normal_N=.4,
                  reference_vacuum_kpa=60, reference_surface="smooth",
                  vacuum=dict(basis="trial", minimum_kpa=[45, 45]))
    data["redesign"] = dict(basis="new stock", options=dict(small=option),
                            rear=dict(front, male_thread="M5", projection_mm=4.5, tool_radius_mm=5),
                            rear_pilot_depth_mm=7, boss_diameter_mm=10, min_wall_mm=1.5,
                            radial_error_mm=.1, thickness_loss_mm=.2, min_end_gap_mm=1,
                            density_kg_m3=2700, export_step=True)
    return data


def evaluate(data):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.step_access import _cylinder

    seat = box(-18, 20, -8, 36, 6, 16)
    for x in (-6, 6):
        seat = BRepAlgoAPI_Cut(seat, _cylinder((x, 0., 0.), (0., 1., 0.), 1., 19., 27.)).Shape()
    return check_surface(PickupSurface(**data), {"cap": box(-10, -4, -4, 20, 4, 8)}, seat=seat)["redesign"]


def test_candidate_preserves_lip_height_and_steps_but_does_not_rate_the_joint():
    result = evaluate(inputs())
    assert result["preferred"] is None and not result["purchase_authorized"] and not result["production_release"]
    option = result["options"]["small"]
    section = option["nominal_boss_section"]
    assert section["remaining_wall_mm"] == pytest.approx(2.4)
    assert not section["strength_verified"]
    assert option["boss_height_mm"] == 14.5
    check = option["checks"][option["local_trial_index"]]
    assert check["pressure"]["outer_area_only"] and "missing_joint_capacity" in check["pressure"]["issues"]
    assert len(check["source_ring"]+check["destination_ring"]) == 4
    trial = option["seat_trial"]
    assert trial["pilots_only"] and trial["transverse_holes_preserved"] and not trial["assembly_verified"]
    assert hashlib.sha256(base64.b64decode(trial["step_base64"])).hexdigest() == trial["sha256"]
    assert len(trial["new_holes_mm"]) == 4
    assert trial["new_holes_mm"][0][2:] == pytest.approx([2.5, 5.5, 19])
    assert trial["new_holes_mm"][1][2:] == pytest.approx([4.2, 19, 26])


def test_nominal_annulus_comparison_is_not_a_strength_rating():
    from cadmcp.cup_redesign import boss_section

    assert boss_section(5, 5, .15) is None
    large, small = (boss_section(d, 5, .15) for d in (10, 9))
    assert small["remaining_wall_mm"] == pytest.approx(1.85)
    ratio = small["nominal_bending_mpa_per_nmm"]/large["nominal_bending_mpa_per_nmm"]
    assert ratio == pytest.approx(.9*(10000-625)/(6561-625))


@pytest.mark.parametrize("field,value,reason", [
    ("rear_pilot_depth_mm", 4, "insufficient_pilot_depth"),
    ("min_wall_mm", 3, "boss_wall"),
    ("radial_error_mm", .2, "position_allowance"),
    ("theoretical_normal_N", .001, "exceeds_catalog_reference"),
    ("height_mm", 21, "nonpositive_boss"),
])
def test_bad_replacement_has_no_step(field, value, reason):
    data = inputs()
    spec = data["redesign"]
    (spec if field in spec else spec["options"]["small"])[field] = value
    option = evaluate(data)["options"]["small"]
    assert option["seat_trial"] is None and option["local_trial_index"] is None
    assert all(reason in check["issues"] for check in option["checks"])


def test_redesign_requires_seat_and_different_pilots():
    with pytest.raises(ValueError, match="registered seat"):
        PickupSurface(**dict(inputs(), seat_trial=None))
    data = inputs()
    data["redesign"]["rear"]["male_thread"] = "M3"
    with pytest.raises(ValueError, match="larger rear pilot"):
        PickupSurface(**data)
