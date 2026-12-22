from hashlib import sha256
import base64
import math

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import apply
from cadmcp.jaw_family import JawFamily, compare_jaws
from cadmcp.top_pickup import _frame, compare_top
from test_jaw_fit import drive  # noqa: F401
from test_jaw_grip_trial import study
from test_jaw_pickup import box
from test_jaw_release import release


def pair():
    return dict(project="Trial", revision="01", part_no="PLATE", material="AL6061",
                basis="test", center_xy_mm=[0, 0], length_mm=72, width_mm=18,
                thickness_mm=6, mount_pitch_mm=56, mount_bore_mm=4.5, mount_radius_mm=4,
                min_web_mm=1.5, min_radial_fit_mm=.04, position_error_mm=.3,
                edge_reserve_mm=.2, backing_depth_mm=.5, projection_mm=18,
                angles_deg=[0, -30], patterns=[dict(pitch_mm=v, shift_x_mm=0) for v in [12, 20]],
                options=[dict(name="small", basis="test", max_lip_mm=7, stem_min_mm=3.95, stem_max_mm=4,
                              bore_mm=4.2, bore_deviation_mm=.02, tool_radius_mm=4.5)],
                vacuum=dict(small=dict(basis="trial", minimum_kpa=[40, 40],
                                       loss=dict(basis="trial", evidence="trial", detection_ms=50,
                                                 braking_ms=150, securing_ms=900,
                                                 intervals=[dict(end_ms=200, minimum_kpa=[20, 20]),
                                                            dict(end_ms=1100, minimum_kpa=[0, 0])]))))


def args():
    data = release()
    data["campaign"].update(grip=study()["campaign"]["grip"], top_pickup={"a": pair()})
    return data


def test_pair_and_common_interference_bind_to_the_same_product():
    q = JawFamily(**args()).campaign
    # The Z span gives the straight pair 12 mm per side. The 20 mm
    # pattern overhangs the edge, even though its two centres fit.
    work = box(-39, -12, -12, 2, 24, 24)
    head = dict(moving=dict(Product=work, Minus=box(-25, -2, -2, 5, 4, 4)), center=(-38, 0, 0),
                mass=.01, sha256="a"*64)
    side = dict(seated_overlap_mm3=dict(stop=1.5), issues=["seated_product_interference"])
    report = compare_top(q.top_pickup["a"], "a", q.grip.products["a"], head,
                         {"stop": box(-45, -10, -10, 6, 20, 20)}, q.routes["a"], 16, side, True)
    assert report["common_interference_mm3"] == side["seated_overlap_mm3"]
    assert report["contact_step_sha256"] == "a"*64
    assert not report["preferred"] and not report["lifting_verified"] and not report["motion_authorized"]
    assert report["trials"][1]["issue"] == "edge_or_recess"
    row = report["trials"][report["trial_index"]]
    assert row["pattern"] == 0 and row["minimum_margin_mm"] > 0
    p = row["loads"]["pressure"]
    assert {"loss_pressure_shortfall", "loss_horizon_shorter_than_shared_duty",
            "unknown_effective_area"} <= set(p["issues"])
    assert p["loss"]["first_unsupported_interval"]["start_ms"] == 200
    assert "stop:stop" in row["loads"]["cases"]
    t = report["trial"]
    assert t["withdrawal"]["status"] == "clear"
    assert t["spec"]["drawing"]["title_block"]["designer"] == "AI"
    for k in ("layout", "plate"):
        assert sha256(base64.b64decode(t[k]["step_base64"])).hexdigest() == t[k]["sha256"]
    assert t["plate"]["inverse_same_solid"] and t["plate"]["hole_count"] == 4


def test_release_with_no_top_footprint_does_not_create_a_job(drive):
    def scene(_):
        return {"stop": box(-46, -25, -10, 7, 50, 20)}, None

    result = compare_jaws(JawFamily(**args()), drive, dict(a=box(), b=box()), load_scene=scene)
    campaign = result["campaign"]
    top = campaign["release"]["products"]["a"]["top_pickup"]
    assert top["status"] == "no_test_layout"
    assert "trial" not in top and not campaign["jobs"] and not campaign["selection"]["preferred"]


def test_rotated_plate_uses_drive_coordinates():
    assert apply(_frame(0), (1, 2, 3)) == pytest.approx((3, -2, 1))
    assert apply(_frame(45), (1, -2, 2)) == pytest.approx((2*math.sqrt(2), 0, 1))


@pytest.mark.parametrize("fault", ["pressure", "unknown", "vertical", "angle", "release", "grip", "error", "number"])
def test_incomplete_or_conflicting_trial_rejected(fault):
    data = args()
    c = data["campaign"]
    t = c["top_pickup"]["a"]
    if fault == "pressure":
        t["vacuum"]["small"]["effective_diameter_mm"] = 8
    elif fault == "unknown":
        c["top_pickup"] = {"other": t}
    elif fault == "vertical":
        c["grip"]["products"]["a"]["vertical_axis"] = "Z"
    elif fault == "angle":
        t["angles_deg"] = [0, 0]
    elif fault in ("release", "grip"):
        del c[fault]
    elif fault == "error":
        t["position_error_mm"] = .01
    else:
        t["part_no"] = "Test-1"
    with pytest.raises(ValidationError):
        JawFamily(**data)
