import math

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.pickup_surface import check_surface
from cadmcp.pickup_surface import PickupSurface
from test_guide_travel import box


def request(turn=180):
    def head(k, pose):
        cups = [dict(name=k+str(x), lip_local_mm=[0, 0, 0], product_local_mm=[x, 0, 0],
                     cup_world_mm=translate(x, 0, 0), normal_local=[0, 1, 0]) for x in (-6, 6)]
        ref = dict(name="cap", configuration="a", sha256="1"*64,
                   held_world_mm=translate(0, 0, 0), target_world_mm=pose)
        return dict(occurrence=k, station=k, plate="seat"+k, contact=ref, cups=cups, bore_mm=2)
    export = dict(native="cap.SLDPRT", native_sha256="1"*64, configuration="a", step="cap.step", sha256="2"*64)
    return dict(source=head("A", translate(0, 0, 0)),
                destination=head("B", matmul(translate(20, 0, 0), rotate_xyz(0, turn, 0))),
                basis="test", products=dict(cap=export), tolerance_mm=.01, travel_world_mm=[20, 0, 0],
                radius_mm=1, sampled_radius_mm=1, radial_reserve_mm=.1, pitch_trials_mm=[11, 10, 8],
                min_web_mm=2)


def cap():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    return BRepAlgoAPI_Cut(box(-10, -3, -4, 20, 3, 8), box(6.8, -.15, -.3, .5, 1, .6)).Shape()


def test_registered_pair_does_not_hide_recess_or_orientation():
    out = check_surface(PickupSurface(**request()), {"cap": cap()})
    assert out["rotation_deg"] == pytest.approx(180) and out["reversed_order"]
    assert out["components"]["cap"]["difference"]["gap_mm"] > .01
    row = out["trials"][0]
    assert row["source_ring"][1]["max_gap_mm"] == pytest.approx(.15)
    assert row["source"][1]["edge_distance_mm"] == pytest.approx(.8)
    assert not row["geometry_candidate"]
    assert out["closest_candidate_index"] == 1
    assert out["trials"][1]["each_shift_mm"] == -.5
    assert not any(out[k] for k in ("production_release", "seal_verified", "motion_authorized",
                                   "geometry_equivalence_verified", "plate_verified"))


def test_continuous_footprint_catches_gap_between_rays():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    x, z = 6+math.cos(math.radians(2.5)), math.sin(math.radians(2.5))
    shape = BRepAlgoAPI_Cut(box(-10, -3, -4, 20, 3, 8), box(x-.01, -.3, z-.01, .02, 1, .02)).Shape()
    out = check_surface(PickupSurface(**request(0)), {"cap": shape})
    row = out["trials"][0]
    assert row["source_ring"][1]["max_gap_mm"] == pytest.approx(0)
    assert row["source"][1]["margin_mm"] < 0 and not row["geometry_candidate"]
    assert not out["components"]["cap"]["difference"] and not out["geometry_equivalence_verified"]


def test_identity_and_web_do_not_override_recorded_gap():
    q = request(0)
    q["min_web_mm"] = 11
    q["source"]["cups"][0]["sampled_gaps_mm"] = [.5]
    out = check_surface(PickupSurface(**q), {"cap": box(-10, -3, -4, 20, 3, 8)})
    assert out["closest_candidate_index"] is None and "recorded_lip_gap" in out["issues"]
    assert out["seat_trial"] is None and not out["seal_verified"]


def test_reject_source_drift_and_bad_poses():
    q = request()
    q["destination"]["contact"]["configuration"] = "other"
    with pytest.raises(ValueError, match="configuration"):
        PickupSurface(**q)
    with pytest.raises(ValueError, match="radius"):
        PickupSurface(**dict(request(), sampled_radius_mm=1.2))
    with pytest.raises(ValueError, match="center"):
        check_surface(PickupSurface(**dict(request(), travel_world_mm=[21, 0, 0])), {})
    with pytest.raises(ValueError, match="pitch direction"):
        check_surface(PickupSurface(**request(90)), {})
    q = request()
    q["source"]["cups"][0]["lip_local_mm"] = [0, 0, 1]
    with pytest.raises(ValueError, match="does not register"):
        check_surface(PickupSurface(**q), {})


def test_seat_is_new_build_and_reregistered():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.step_access import _cylinder

    plate = box(-10, 1, -4, 20, 3, 8)
    for x in (-6, 6):
        plate = BRepAlgoAPI_Cut(plate, _cylinder((x, 0., 0.), (0., 1., 0.), 1., 0., 5.)).Shape()
    q = request()
    q["seat_trial"] = dict(seat=dict(q["products"]["cap"], native_sha256="3"*64, sha256="4"*64),
                           source_world_mm=translate(0, 0, 0), destination_world_mm=translate(0, 0, 0))
    trial = check_surface(PickupSurface(**q), {"cap": cap()}, seat=plate)["seat_trial"]
    assert trial["new_build_only"] and trial["refilled_blank_matches"] and not trial["production_release"]
    assert "step_base64" not in trial
    assert [p[0] for p in trial["new_holes_mm"]] == [-5.5, 5.5]
    q["seat_trial"]["destination_world_mm"] = translate(1, 0, 0)
    with pytest.raises(ValueError, match="seat bores"):
        check_surface(PickupSurface(**q), {"cap": cap()}, seat=plate)
