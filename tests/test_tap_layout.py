import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.adapters.solidworks.tap_layout import _sketch, read_tap
from cadmcp.hole_check import HoleCheck, check_hole_callouts
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.tap_layout import compare_spec, resolve_layout


def measurement():
    def rim(x, z):
        return dict(radius_mm=2.5, center_mm=[x, 0, z], axis=[0, 0, -1])
    walls = [dict(diameter_mm=5, area_mm2=50*math.pi, rims=[rim(-40, 10), rim(-40, 0)]),
             dict(diameter_mm=5, area_mm2=50*math.pi, rims=[rim(40, 0), rim(40, 10)])]
    for wall in walls:
        wall["body"] = "Plate"
    points = [[40, 0, 0], [-40, 0, 0], [50, 0, 0], [0, -50, 0]]
    return dict(status="read", walls=walls,
                sketches=[dict(name="Profile", normal=[1, 0, 0], points=points.copy()),
                          dict(name="Positions", normal=[0, 0, -1], points=points)])


def request():
    return dict(configuration="D", holes=[dict(name="T", standard="ISO", size="M6", type="tapped",
                tap_layout=dict(bore_mm=5, sites=[dict(start_mm=[x, 0, 0], end_mm=[x, 0, 10]) for x in [40, -40]]))])


def part():
    return dict(kind="part", configuration="D", features=[
        dict(name="T", type="HoleWzd", hole_definition=dict(status="read", type="tapped", standard="ISO", size="M6"),
             tap_layout=resolve_layout(measurement()))])


def test_rim_order_is_independent_of_position_sketch_and_site_order():
    data = part()
    result = check_hole_callouts(data, HoleCheck(**request()))
    actual = result["holes"][0]["geometry"]["actual"]
    assert result["ok"] and actual["sketch"] == "Positions" and len(actual["sites"]) == 2
    assert not actual["machining_direction_verified"] and not actual["engagement_verified"]
    for s in actual["sites"]:
        s["start_mm"], s["end_mm"] = s["end_mm"], s["start_mm"]
    report = check_hole_callouts(data, HoleCheck(**request()))
    assert not report["ok"] and report["holes"][0]["status"] == "geometry_mismatch"


@pytest.mark.parametrize("reason", ["missing", "extra", "partial", "ambiguous", "both_ends", "skew",
                                     "missing_point", "wrong_radius", "invalid_axis", "nan", "short"])
def test_incomplete_or_ambiguous_evidence_never_passes(reason):
    m = measurement()
    w, sk = m["walls"][0], m["sketches"][1]
    if reason == "missing":
        m["walls"].pop()
    elif reason == "extra":
        m["walls"].append(w)
    elif reason == "partial":
        w["area_mm2"] -= .01
    elif reason == "ambiguous":
        m["sketches"].append(sk)
    elif reason == "both_ends":
        sk["points"].append([40, 0, 10])
    elif reason == "skew":
        sk["normal"] = [0, 1, 0]
    elif reason == "missing_point":
        sk["points"].pop(0)
    elif reason == "wrong_radius":
        w["rims"][0]["radius_mm"] += .01
    elif reason == "invalid_axis":
        w["rims"][0]["axis"] = [0, 1, 0]
    elif reason == "nan":
        w["diameter_mm"] = float("nan")
    elif reason == "short":
        w["rims"].pop()
    data = part()
    data["features"][0]["tap_layout"] = resolve_layout(m)
    assert not check_hole_callouts(data, HoleCheck(**request()))["ok"]


def test_rotated_sketch_translation_and_rejected_scale():
    tr = [0, 0, 1, -1, 0, 0, 0, -1, 0, .035, .010, 0, 1, 0, 0, 0]
    sketch = SimpleNamespace(ModelToSketchTransform=SimpleNamespace(ArrayData=tr))
    parent = SimpleNamespace(Name="p", GetSpecificFeature2=lambda: sketch)
    ex = SimpleNamespace(_qi=lambda p, _: p, _sketch_points=lambda _: {1: SimpleNamespace(X=0, Y=0, Z=0)})
    assert _sketch(ex, parent) == dict(name="p", normal=[1, 0, 0], points=[[0, 35, 10]])
    tr[12] = 2
    with pytest.raises(ValueError):
        _sketch(ex, parent)
    assert read_tap(ex, None)["status"] == "unverified"


def test_untyped_sketch_parents_are_bound_before_calling_methods():
    raw = SimpleNamespace(GetTypeName2="ProfileFeature")
    identity = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
    sketch = SimpleNamespace(ModelToSketchTransform=SimpleNamespace(ArrayData=identity))
    typed = SimpleNamespace(Name="Locations", GetTypeName2=lambda: "ProfileFeature",
                            GetSpecificFeature2=lambda: sketch)
    feature = SimpleNamespace(GetFaces=lambda: [], GetParents=lambda: [raw])
    ex = SimpleNamespace(_qi=lambda obj, kind: typed if obj is raw and kind == "Feature" else obj,
                         _sketch_points=lambda _: {})
    result = read_tap(ex, feature)
    assert result["sketches"][0]["name"] == "Locations"
    assert resolve_layout(result)["status"] == "unverified"


def test_no_wrong_kind_duplicate_or_empty_sites():
    req = request()
    item = req["holes"][0]
    item["type"] = "counterbore"
    with pytest.raises(ValidationError):
        HoleCheck(**req)
    item["type"] = "tapped"
    for sites in [[], item["tap_layout"]["sites"][:1]*2]:
        item["tap_layout"]["sites"] = sites
        with pytest.raises(ValidationError):
            HoleCheck(**req)


def proposed(side="bottom"):
    return PartSpec(name="Preview", part_no="P1", title="Test", material="Q235A", material_density_kg_m3=7777, parameters={"Pitch": 80},
                    base=dict(type="extrude", profile=dict(shape="rect", width=100, height=100), thickness=10),
                    features=[dict(feature="hole", name=name, face=side, type="tapped", size="M6",
                                   positions=[[expr, 0]]) for name, expr in [("B", "Pitch/2"), ("A", "-Pitch/2")]])


def test_compare_regrouped_part_by_both_centers_and_report_flips():
    data = part()
    candidate = resolve_part(proposed())
    data["features"].append(dict(name="C", type="HoleWzd", suppressed=True))
    result = compare_spec(data, "D", candidate)
    assert result["ok"] and not result["production_release"]
    assert not compare_spec(data, "E", candidate)["ok"]
    flipped = compare_spec(data, "D", resolve_part(proposed("top")))
    assert not flipped["ok"] and all(c["different_fields"] == ["start_side"] for c in flipped["comparisons"])
    data["features"][-1]["suppressed"] = False
    missing = compare_spec(data, "D", candidate)
    assert not missing["ok"] and missing["unresolved_features"] == ["C"]


@pytest.mark.parametrize("error", ["bore", "designation", "location", "extra", "missing", "duplicate"])
def test_compare_spec_rejects_conflicts(error):
    data = part()
    hole = data["features"][0]
    layout = hole["tap_layout"]
    if error == "bore":
        layout["bore_mm"] = 5.01
    elif error == "designation":
        hole["hole_definition"]["size"] = "M5"
    elif error == "location":
        layout["sites"][0]["end_mm"][2] += .01
    elif error == "extra":
        layout["sites"].append(dict(start_mm=[0, 0, 0], end_mm=[0, 0, 10]))
    elif error == "missing":
        layout["sites"].pop()
    elif error == "duplicate":
        layout["sites"].append(layout["sites"][0])
    assert not compare_spec(data, "D", resolve_part(proposed()))["ok"]


def test_shared_sketch_points_count_once_per_physical_wall():
    raw = measurement()
    points = raw["sketches"][1]["points"]
    points.extend(points.copy())
    assert len(resolve_layout(raw)["sites"]) == 2


@pytest.mark.parametrize("error", ["none", "apex", "wrong_apex", "wrong_apex_rim", "apex_area", "apex_axis",
                                   "area", "missing", "wrong_end", "split", "axis", "angle", "duplicate",
                                   "different_body", "no_wall_body", "no_tip_body"])
def test_drill_tips_must_be_closed_and_match_opposite_ends(error):
    raw = measurement()
    angle = math.radians(59)
    raw["tips"] = [dict(body="Plate", center_mm=[x, 0, 10], radius_mm=2.5, axis=[0, 0, 1], half_angle_rad=angle,
                        area_mm2=math.pi*2.5**2/math.sin(angle),
                        rims=[dict(center_mm=[x, 0, 10], radius_mm=2.5, axis=[0, 0, -1])]) for x in [40, -40]]
    t = raw["tips"][0]
    if "apex" in error:
        t.update(center_mm=[40, 0, 10+2.5/math.tan(angle)], radius_mm=0)
        if error == "wrong_apex":
            t["center_mm"][2] += .01
        elif error == "wrong_apex_rim":
            t["rims"][0]["center_mm"][0] += .01
        elif error == "apex_area":
            t["area_mm2"] -= 1
        elif error == "apex_axis":
            t["axis"][2] = -1
    if error == "area":
        t["area_mm2"] -= 1
    elif error == "missing":
        raw["tips"].pop()
    elif error == "wrong_end":
        t["center_mm"][2] = t["rims"][0]["center_mm"][2] = 0
    elif error == "split":
        t["rims"] = [None, None]
    elif error == "axis":
        t["axis"][2] = -1
    elif error == "angle":
        t["half_angle_rad"] = 0
    elif error == "duplicate":
        raw["tips"][1] = t
    elif error == "different_body":
        t["body"] = "Tube"
    elif error == "no_wall_body":
        raw["walls"][1].pop("body")
    elif error == "no_tip_body":
        t.pop("body")
    result = resolve_layout(raw)
    if error in ("none", "apex"):
        assert result["status"] == "located" and result["verified_tip_count"] == 2
    else:
        assert result["status"] == "unverified" and "sites" not in result
        if error == "different_body":
            assert result["reason"] == "cross_body_tip"
            assert [s["different_body"] for s in result["tip_checks"]] == [False, True]
            assert all(s["full_cone"] for s in result["tip_checks"])
            data = part()
            data["features"][0]["tap_layout"] = result
            assert not check_hole_callouts(data, HoleCheck(**request()))["ok"]
            assert not compare_spec(data, "D", resolve_part(proposed()))["ok"]


def trimmed():
    raw = measurement()
    raw["walls"].pop()
    # Intersect the cone base (radius 2.5) with a parallel cylinder of
    # radius 3 offset by 2. The cut edge reaches x=-41 at its deepest.
    x = (2.5**2 + 2**2 - 3**2)/4
    y = math.sqrt(2.5**2 - x**2)
    a, b = [-40+x, y, 10], [-40+x, -y, 10]
    angle = math.radians(59)
    arc = dict(kind="circle", closed=False, points_mm=[a, [-37.5, 0, 10], b],
               neighbors=[dict(kind="other"), dict(kind="plane", normal=[0, 0, -1])])
    cut = dict(kind="curve", closed=False, points_mm=[b.copy(), [-41, 0, 10+1.5/math.tan(angle)], a.copy()],
               neighbors=[dict(kind="cylinder", internal=False, radius_mm=3, point_mm=[-38, 0, 0],
                               axis=[0, 0, -1]), dict(kind="other")])
    raw["tips"] = [dict(body="Tube", center_mm=[-40, 0, 10], radius_mm=2.5, axis=[0, 0, 1],
                        half_angle_rad=angle, area_mm2=12, rims=[None, None], trims=[cut, arc])]
    return raw


@pytest.mark.parametrize("same", [True, False])
def test_trim_is_diagnostic_only(same):
    raw = trimmed()
    if same:
        raw["tips"][0]["body"] = "Plate"
    result = resolve_layout(raw)
    assert result["status"] == "unverified" and not result["production_release"] and "sites" not in result
    assert result["reason"] == ("trimmed_tip" if same else "cross_body_tip")
    row, = result["tip_checks"]
    assert row["different_body"] != same and not row["full_cone"]
    assert row["trim"]["kind"] == "external_cylinder"
    assert row["trim"]["max_sampled_boundary_depth_mm"] == pytest.approx(1.5/math.tan(math.radians(59)))


@pytest.mark.parametrize("error", ["arc", "gap", "depth", "nan", "internal", "radius", "axis", "normal", "area"])
def test_wrong_trim_never_classified_as_outer_cylinder(error):
    raw = trimmed()
    tip = raw["tips"][0]
    cut, arc = tip["trims"]
    cylinder = cut["neighbors"][0]
    if error == "arc":
        arc["points_mm"][1][0] = -42.5
    elif error == "gap":
        cut["points_mm"][0] = cut["points_mm"][-1]
    elif error == "depth":
        cut["points_mm"][1][2] += .1
    elif error == "nan":
        cut["points_mm"][1][2] = math.nan
    elif error == "internal":
        cylinder["internal"] = True
    elif error == "radius":
        cylinder["radius_mm"] += .1
    elif error == "axis":
        cylinder["axis"] = [0, 1, 0]
    elif error == "normal":
        arc["neighbors"][1]["normal"][2] = 1
    elif error == "area":
        tip["area_mm2"] = math.pi*2.5**2/math.sin(tip["half_angle_rad"])
    result = resolve_layout(raw)
    assert result["status"] == "unverified" and "tip_checks" not in result
