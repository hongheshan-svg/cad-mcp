import math
from copy import deepcopy

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.gateway.server import init
from cadmcp.screw_readback import ScrewReadback, check_screw_readback
import retired_entries as retired


def data():
    site = dict(tap="Disk", plate="Plate", entry_mm=[1, 2, 3], inward=[-1, 0, 0],
                drill_diameter_mm=3.3, drill_depth_mm=10.1, clearance_diameter_mm=4.5, web_mm=3.8,
                seat_diameter_mm=8, seat_depth_mm=4.2)
    screw = dict(instance="Bolt", site=site, shoulder_mm=[4.8, 2, 3], tip_mm=[-5.2, 2, 3],
                 major_mm=4, thread_depth_mm=8, shank_mm=4, root_mm=4.4, head_mm=7, head_height_mm=4,
                 tip_diameter_mm=3.6, tip_chamfer_mm=.2)
    return dict(basis="solid reference", method="exact", screws=[screw], unconfirmed_count=0,
                hits=[dict(components=["Disk", "Bolt"], volume_mm3=24.64003478088,
                           centroid_mm=[-2.07009711213584, 2, 3])])


def check(raw):
    return check_screw_readback(ScrewReadback.model_validate(raw))


def drawing():
    raw = data()
    thread = dict(source="plate drawing A", major_mm=4, pitch_mm=.7, hand="RH", tolerance="6H")
    raw["tap_groups"] = [dict(tap="Disk", thread=thread, quantity=1, entries_mm=[[1, 2, 3]],
                              inward=[-1, 0, 0], pilot_mm=3.3, pilot_depth_mm=10.1,
                              thread_depth_mm=8, through=False)]
    raw["screws"][0].update(through_tap=False, external_thread=dict(thread, source="supplier", tolerance="6g"))
    return raw


def test_nominal_match_does_not_release_or_waive():
    raw = drawing()
    result = check(raw)
    assert result["drawing_check"]["status"] == "nominal_only"
    assert result["pilot_pattern_indices"] == [0] and not result["production_release"]
    raw["screws"][0].pop("external_thread")
    report = check(raw)["drawing_check"]
    assert report["status"] == "hold"
    assert report["rows"][0]["pair_issues"] == ["external_thread_unverified"]


@pytest.mark.parametrize("field,value", [("pitch_mm", .5), ("major_mm", 5), ("hand", "LH"), ("hand", "unknown")])
def test_external_mismatch(field, value):
    raw = drawing()
    raw["screws"][0]["external_thread"][field] = value
    result = check(raw)
    assert result["drawing_check"]["status"] == "hold"
    assert result["pilot_pattern_indices"] == [0]


@pytest.mark.parametrize("change,issue", [
    (dict(inward=[1, 0, 0]), "axis"), (dict(thread_depth_mm=7), "thread_depth"),
    (dict(pilot_depth_mm=10), "pilot_depth"), (dict(pilot_mm=3.2), "pilot"),
    (dict(through=True, thread_depth_mm=10.1), "through_mismatch"),
    (dict(tap="Other"), "missing_entry"),
    (dict(quantity=2, entries_mm=[[1, 2, 3], [1, 2, 3]]), "ambiguous_entry"),
])
def test_drawing_mismatch(change, issue):
    raw = drawing()
    raw["tap_groups"][0].update(change)
    report = check(raw)["drawing_check"]
    assert report["status"] == "hold" and issue in report["rows"][0]["drawing_issues"]


def test_missing_and_unused_entries():
    raw = drawing()
    raw["tap_groups"][0]["quantity"] = 2
    with pytest.raises(ValidationError):
        check(raw)
    raw["tap_groups"][0]["entries_mm"].append([1, 2, 4])
    report = check(raw)["drawing_check"]
    assert report["status"] == "hold" and report["unused_entries"] == [[0, 1]]


def two_faces():
    raw = drawing()
    raw["tap_groups"][0]["drawing_face"] = "正面"
    other = deepcopy(raw)
    screw = other["screws"][0]
    screw.update(instance="Second", shoulder_mm=[-22.8, 2, 3], tip_mm=[-12.8, 2, 3])
    screw["site"].update(plate="BackPlate", inward=[1, 0, 0], entry_mm=[-19, 2, 3])
    group = other["tap_groups"][0]
    group.update(drawing_face="背面", inward=[1, 0, 0], entries_mm=[[-19, 2, 3]])
    hit = other["hits"][0]
    hit.update(components=["Second", "Disk"], centroid_mm=[-15.92990288786416, 2, 3])
    for key in ("hits", "screws", "tap_groups"):
        raw[key].extend(other[key])
    return raw


def test_dual_face_trial_notes():
    raw = two_faces()
    raw["tap_groups"].reverse()
    notes = check(raw)["trial_notes"]
    assert notes["status"] == "diagnostic_only" and not notes["production_release"]
    assert notes["notes"][1:4] == ["正面每站 1 件 M4×10，共 1 件。", "背面每站 1 件 M4×10，共 1 件。",
                                  "正面伸入 6.2，背面伸入 6.2。"]
    assert "禁止投产" in notes["notes"][0] and "2 处" in notes["notes"][4]


@pytest.mark.parametrize("fault", ["missing", "axis", "order", "thickness", "unconfirmed", "unrelated", "volume"])
def test_no_trial_notes_on_ambiguous_evidence(fault):
    raw = two_faces()
    back = raw["tap_groups"][1]
    if fault == "missing":
        back.pop("drawing_face")
    elif fault == "axis":
        back["inward"] = [0, 0, 1]
    elif fault == "order":
        back["entries_mm"][0][0] = 21
    elif fault == "thickness":
        back["entries_mm"][0][0] = -9
    elif fault == "unconfirmed":
        raw["unconfirmed_count"] = 1
    elif fault == "unrelated":
        raw["hits"].append(dict(components=["Plate", "Disk"], volume_mm3=5))
    else:
        raw["hits"][1]["volume_mm3"] += .1
    result = check(raw)["trial_notes"]
    assert result["status"] == "hold" and not result["notes"]


def test_known_frustum_and_unrelated_clash_preserved():
    raw = data()
    raw["unconfirmed_count"] = 1
    raw["hits"].append(dict(components=["Bolt", "Plate"], volume_mm3=1))
    result = check(raw)
    assert result["pilot_pattern_indices"] == [0] and result["other_hit_indices"] == [1]
    assert not result["production_release"] and result["confirmed_count"] == 2 and result["unconfirmed_count"] == 1
    assert result["screws"][0]["margins_mm"]["fillet_radial"] == pytest.approx(.05)


def test_m8_reference_with_tip_narrower_than_pilot():
    raw = data()
    raw["screws"][0].update(shoulder_mm=[31, -14, 18.6], tip_mm=[31, -14, 38.6],
                            major_mm=8, thread_depth_mm=16, shank_mm=8, root_mm=8.4, head_mm=13,
                            head_height_mm=8, tip_diameter_mm=6.2, tip_chamfer_mm=.9)
    raw["screws"][0]["site"].update(entry_mm=[31, -14, 30], inward=[0, 0, 1], drill_diameter_mm=6.8,
                                     drill_depth_mm=20, clearance_diameter_mm=9, web_mm=11.4,
                                     seat_diameter_mm=15, seat_depth_mm=9.2)
    # Cylinder over 7.7 mm plus the 0.6 mm of chamfer still outside the 6.8 pilot.
    raw["hits"][0].update(volume_mm3=35.484*math.pi, centroid_mm=[31, -14, 30 + 141.8586/35.484])
    result = check(raw)
    assert result["pilot_pattern_indices"] == [0] and result["confirmed_count"] == 1
    assert result["screws"][0]["margins_mm"]["fillet_radial"] == pytest.approx(.3)


def test_flat_end():
    raw = data()
    raw["screws"][0].update(tip_chamfer_mm=0, tip_diameter_mm=4)
    raw["hits"][0].update(centroid_mm=[-2.1, 2, 3], volume_mm3=6.2*math.pi*(4-1.65**2))
    assert check(raw)["pilot_pattern_indices"] == [0]


@pytest.mark.parametrize("field,value,issue", [
    ("tip_mm", [2,2,3], "no_entry"), ("tip_mm", [-8,2,3], "thread_reserve"),
    ("tip_mm", [-5.2,2.4,3], "pose_mismatch"), ("shoulder_mm", [4.9,2,3], "pose_mismatch"),
    ("root_mm", 4.5, "fillet_radial"), ("head_mm", 8, "head_radial"), ("head_height_mm", 5, "head_recess"),
    ("major_mm", 3.8, "diameter_mismatch"), ("tip_mm", [.9, 2, 3], "unsupported_tip")])
def test_bad_screw(field, value, issue):
    raw = data()
    raw["screws"][0][field] = value
    if issue == "no_entry":
        raw["hits"] = []
    result = check(raw)
    assert not result["pilot_pattern_indices"] and issue in result["screws"][0]["issues"]


@pytest.mark.parametrize("tip", [3.3, 3.2, 2.8])
def test_taper_crossing_pilot_only_counts_positive_overlap(tip):
    raw = data()
    raw["screws"][0]["tip_diameter_mm"] = tip
    # Independent midpoint quadrature over the full taper including the free end.
    n = 10000
    areas = [max(0, (2 - (2-tip/2)*(i+.5)/n)**2-1.65**2) for i in range(n)]
    body = 6*(4-1.65**2)
    volume = body + sum(areas)*.2/n
    moment = 3*body + sum(a*(6+.2*(i+.5)/n) for i, a in enumerate(areas))*.2/n
    raw["hits"][0].update(volume_mm3=volume*math.pi, centroid_mm=[1-moment/volume, 2, 3])
    result = check(raw)
    assert result["pilot_pattern_indices"] == [0] and not result["production_release"]
    raw["hits"][0]["centroid_mm"][0] += .001
    assert check(raw)["other_hit_indices"] == [0]


@pytest.mark.parametrize("fault", ["volume", "centroid", "absent", "multiple", "wrong_pair"])
def test_no_credit_for_partial_evidence(fault):
    raw = data()
    hit = raw["hits"][0]
    if fault == "multiple":
        raw["hits"].append(hit.copy())
    elif fault == "volume":
        hit["volume_mm3"] += .001
    elif fault == "absent":
        hit.pop("centroid_mm")
    elif fault == "wrong_pair":
        hit["components"][1] = "Other"
    else:
        hit["centroid_mm"][1] += .1
    result = check(raw)
    assert result["other_hit_indices"] == list(range(len(raw["hits"])))
    assert result["screws"][0]["issues"] == ["pilot_overlap_unverified"]


def test_ambiguous_or_approximate_inputs_rejected():
    raw = data()
    with pytest.raises(ValidationError):
        check(dict(raw, method="bbox"))
    with pytest.raises(ValidationError):
        check(dict(raw, screws=raw["screws"]*2))


def test_mcp(svc):
    server = retired.init(svc)

    async def run():
        result = await server.call_tool("cad_check_screw_readback", {"request": data()})
        assert result.structured_content["pilot_pattern_indices"] == [0]
    anyio.run(run)


@pytest.mark.parametrize("depth, tip, chamfer, volume, center", [
    (8.6, 6.2, .9, 35.484 * math.pi, 141.8586 / 35.484),
    (11.5, 7.2, .35, 158.7090720691516, 5.689646731241),
    (5.5, 8., 0., 24.42 * math.pi, 2.75),
])
def test_pilot_overlap_without_seat(depth, tip, chamfer, volume, center):
    from cadmcp.screw_readback import pilot_overlap

    measured = pilot_overlap(shank_mm=8, pilot_mm=6.8, tip_diameter_mm=tip,
                             tip_chamfer_mm=chamfer, depth_mm=depth)
    assert measured == pytest.approx((volume, center), abs=1e-8)


@pytest.mark.parametrize("bad", [dict(shank_mm=True), dict(pilot_mm=8), dict(tip_diameter_mm=9),
                                 dict(tip_chamfer_mm=0), dict(depth_mm=.35), dict(pilot_mm=math.nan)])
def test_pilot_overlap_rejects_inconsistent_profiles(bad):
    from cadmcp.screw_readback import pilot_overlap

    values = dict(shank_mm=8, pilot_mm=6.8, tip_diameter_mm=7.2, tip_chamfer_mm=.35, depth_mm=11.5)
    with pytest.raises(ValueError):
        pilot_overlap(**(values | bad))


def blind_trial():
    raw = data()
    x = raw["screws"][0]
    x["site"].update(entry_mm=[0, 0, 30], inward=[0, 0, 1], drill_diameter_mm=6.8,
                     drill_depth_mm=20, clearance_diameter_mm=9, web_mm=11.4,
                     seat_diameter_mm=15, seat_depth_mm=9.2)
    x.update(shoulder_mm=[0, 0, 18.6], tip_mm=[0, 0, 52.4], major_mm=8,
             thread_depth_mm=16, shank_mm=8, root_mm=8, head_mm=13, head_height_mm=8,
             tip_diameter_mm=7.2, tip_chamfer_mm=.35, through_tap=False,
             blind_bottom=dict(basis="trial drill point", point_depth_mm=3.4/math.tan(math.radians(59)),
                               solid_depth_mm=40))
    # Piecewise quadrature of the screw minus the drilled hole with a 118 degree point.
    raw["hits"][0].update(volume_mm3=373.17908291835704, centroid_mm=[0, 0, 42.868083788291])
    return raw


def test_tip_beyond_drill_point_is_never_waived():
    raw = blind_trial()
    report = check(raw)
    row, = report["screws"]
    assert "blind_pilot_overrun" in row["issues"]
    bottom = row["blind_bottom"]
    assert bottom["matches_native"]
    assert bottom["beyond_point_mm"] == pytest.approx(.3570738953063)
    assert bottom["extra_over_straight_pilot_mm3"] == pytest.approx(62.429492786)
    assert report["other_hit_indices"] == [0] and not report["pilot_pattern_indices"]
    raw["hits"][0]["centroid_mm"][0] = .1
    assert not check(raw)["screws"][0]["blind_bottom"]["matches_native"]
    raw["screws"][0].pop("blind_bottom")
    assert "blind_pilot_overrun" in check(raw)["screws"][0]["issues"]


@pytest.mark.parametrize("point,projection,tip", [(0, 21.5, 7.2), (2.5, 20.4, 6), (2.5, 21.2, 7.2),
                                                   (2.5, 22.9, 6), (2.5, 22.8, 8)])
def test_bottom_integral_against_radial_slices(point, projection, tip):
    raw = blind_trial()
    x = raw["screws"][0]
    x["blind_bottom"]["point_depth_mm"] = point
    x.update(tip_mm=[0, 0, 30+projection], tip_diameter_mm=tip, tip_chamfer_mm=.35 if tip < 8 else 0)
    result = check(raw)["screws"][0]["blind_bottom"]
    volume = moment = 0
    for a, b in [(0, 20), (20, projection)]:
        step = (b-a)/20000
        for i in range(20000):
            z = a + (i+.5)*step
            r = min(4, tip/2 + (4-tip/2)*(projection-z)/.35)
            hole = 3.4 if z < 20 else (3.4*max(0, 1-(z-20)/point) if point else 0)
            dv = math.pi*max(0, r*r-hole*hole)*step
            volume += dv
            moment += z*dv
    assert result["predicted_volume_mm3"] == pytest.approx(volume, abs=2e-6)
    assert result["predicted_centroid_mm"][2] == pytest.approx(30 + moment/volume, abs=2e-6)


def test_bottom_evidence_limits():
    raw = blind_trial()
    x = raw["screws"][0]
    x["blind_bottom"]["solid_depth_mm"] = 22.3
    assert check(raw)["screws"][0]["blind_bottom"]["status"] == "outside_known_stock"
    x["through_tap"] = True
    with pytest.raises(ValidationError):
        check(raw)
    x["through_tap"] = False
    x["blind_bottom"]["solid_depth_mm"] = 21
    with pytest.raises(ValidationError):
        check(raw)
