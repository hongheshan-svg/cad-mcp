import json
import math
from pathlib import Path
from runpy import run_path

import pytest


SCRIPT = Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_seat_variants.py"
check = run_path(str(SCRIPT))["check"]


def _pair(x=6, radius=8, offset=4, step_offset=5):
    native = {"code": "Seat", "cylinders": [], "faces": [{"type": "plane", "area": 50}]}
    step = {"source": "Seat 示例.STEP", "faces": []}
    for sign in (1, -1):
        y = sign * offset
        rims = [dict(center_mm=[x, y, z], radius_mm=radius, axis=[0, 0, sign]) for z in (10, 4)]
        native["cylinders"].append(dict(origin_mm=[x, y, 4], axis=[0, 0, -1], radius_mm=radius,
                                        circular_rims=rims))
        native["faces"].append(dict(type="cylinder", area=math.pi * radius * 6 / 2))
        y = sign * step_offset
        vertices = [[a, b, z] for z in (4, 10) for a, b in ((x - radius, y), (x, y + sign * radius))]
        step["faces"].append(dict(surface="CYLINDRICAL_SURFACE", axis=[0, 0, 1], center_mm=[x, y, 4],
                                  parameters=[radius], vertices_mm=vertices))
    return dict(native=native, purchase_step=step, drawing_width_mm=26)


@pytest.mark.parametrize("x,radius,offset,step_offset", [(6, 8, 4, 5), (-9, 6, 6, 7)])
def test_native_and_purchase_width_conflict_on_both_seats(x, radius, offset, step_offset):
    data = _pair(x, radius, offset, step_offset)
    # An unrelated side counterbore has the same radius as the root rounds.
    data["native"]["cylinders"].insert(0, dict(axis=[1, 0, 0], radius_mm=radius))
    data["native"]["faces"].insert(0, dict(type="cylinder", area=2 * math.pi * radius * 4))
    result = check(data)
    assert not result["matched"] and result["status"] == "variant_conflict"
    assert result["issues"] == ["native_step_width_mm_mismatch"]
    assert result["native"]["indices"] == [2, 1]
    assert result["native"]["centers_y_mm"] == [-offset, offset]
    assert result["native"]["width_mm"] == 24
    assert result["purchase_step"]["radius_mm"] == radius
    assert result["purchase_step"]["width_mm"] == result["drawing_width_mm"] == 26
    assert result["purchase_minus_native_mm"] == 2


def test_matched_geometry_with_different_radius_and_scale():
    data = _pair(11, 7, 4.5, 4.5)
    data["drawing_width_mm"] = 23
    assert check(data)["status"] == "channel_match"
    data["drawing_width_mm"] = 24
    assert check(data)["issues"] == ["purchase_pdf_step_width_mismatch"]


@pytest.mark.parametrize("fault", ["no_step", "no_code", "wrong_code", "no_area", "full_bore", "ambiguous",
                                   "missing_rim", "off_axis", "wrong_radius", "wrong_span", "bad_vertex",
                                   "non_finite", "boolean", "wrong_axis", "no_faces"])
def test_incomplete_or_inconsistent_records_cannot_verify(fault):
    data = _pair(offset=5)
    native, step = data["native"], data["purchase_step"]
    first = native["cylinders"][0]
    if fault == "no_step":
        del data["purchase_step"]
    elif fault == "no_code":
        del native["code"]
    elif fault == "wrong_code":
        step["source"] = "SeatAlt.STEP"
    elif fault == "no_area":
        native["faces"].pop()
    elif fault == "full_bore":
        native["faces"][1]["area"] *= 4
    elif fault == "ambiguous":
        native["cylinders"].append(first)
        native["faces"].append(native["faces"][1])
    elif fault == "missing_rim":
        first["circular_rims"].pop()
    elif fault == "off_axis":
        first["origin_mm"][0] += 1
    elif fault == "wrong_radius":
        first["circular_rims"][1]["radius_mm"] += .1
    elif fault == "wrong_span":
        first["circular_rims"][0]["center_mm"][2] += 1
        native["faces"][1]["area"] *= 7 / 6
    elif fault == "bad_vertex":
        step["faces"][0]["vertices_mm"][0][0] += 2
    elif fault == "non_finite":
        first["radius_mm"] = float("nan")
    elif fault == "boolean":
        data["drawing_width_mm"] = True
    elif fault == "wrong_axis":
        first["axis"] = [1, 0, 0]
    elif fault == "no_faces":
        step["faces"] = []
    result = check(data)
    assert result["status"] == "insufficient_evidence" and result["issues"] and not result["matched"]
    json.dumps(result, allow_nan=False)


def test_equal_width_does_not_hide_a_changed_radius_or_channel_location():
    data = _pair(offset=5)
    data["purchase_step"] = _pair(-9, 6, 6, 7)["purchase_step"]
    result = check(data)
    assert not result["matched"] and result["purchase_minus_native_mm"] == 0
    assert set(result["issues"]) == {"native_step_radius_mm_mismatch", "native_step_center_x_mm_mismatch"}
