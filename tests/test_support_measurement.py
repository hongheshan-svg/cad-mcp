"""Synthetic local geometry and assembly placements, with no CAD dependency."""
from copy import deepcopy
from itertools import product
import math

import pytest

from cadmcp.support_measurement import check_support_measurements
import retired_entries as retired


def test_gateway_recomputes_geometry_against_request():
    from cadmcp.gateway import server
    from support_study import support_study

    r = support_study()
    r.options = r.options[-1:]
    r.options[0].bore_mm = 10
    r.top.hole_mm = 9
    r.fixed_pitch_mm = (80, 40)
    r.min_pitch_y_mm = 38
    r.passage_width_mm = 55
    r.tool_radius_mm = 14
    planned = retired.cad_plan_support(r)
    assert planned["assembly_review"]["size_mm"] == [120, 80, 70]
    evidence = _inputs()
    args = [r, planned["request_sha256"], planned["plan_sha256"]]
    args.extend(evidence[k] for k in ("bottom", "top", "spacer", "occurrences"))
    assert retired.cad_check_support(*args)["passed"]
    evidence["occurrences"][2]["arm_from_part_mm"][0][3] += 0.01
    assert not retired.cad_check_support(*args)["passed"]


def test_support_adapter_reads_actual_configurations_and_transforms(monkeypatch, tmp_path):
    from types import SimpleNamespace as Obj
    from cadmcp.adapters.solidworks import support

    evidence = _inputs()
    components = []
    parts = {}
    for row in evidence["occurrences"]:
        role = {"a": "bottom", "b": "top", "c": "spacer"}[row["loaded"].rsplit("\\", 1)[1][0]]
        path = tmp_path / (role + ".SLDPRT")
        parts[path] = (role, evidence[role]["hash"])
        doc = Obj(GetPathName=lambda path=path: str(path), record=evidence[role],
                  ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Test")))
        vals = [1, 0, 0, 0, 1, 0, 0, 0, 1]
        vals.extend(axis[-1] / 1000 for axis in row["arm_from_part_mm"][:3])
        components.append(Obj(Name2=row["instance"], GetModelDoc2=lambda doc=doc: doc,
                              GetPathName=doc.GetPathName, ReferencedConfiguration="Test",
                              IsSuppressed=lambda: False, GetSuppression2=lambda: 2,
                              Transform2=Obj(ArrayData=vals + [1, 0, 0, 0])))
    model = Obj(GetComponents=lambda _: components)
    ex = Obj(model=model, _qi=lambda obj, _: obj)
    monkeypatch.setattr(support, "measure_small_solid",
                        lambda ex, doc: {k: v for k, v in doc.record.items() if k not in ("file", "hash")})
    data = support.read_loaded_support(ex, parts)
    assert len(data["occurrences"]) == 6
    assert check_support_measurements(**{**evidence, **data})["passed"]
    components[0].ReferencedConfiguration = "Other"
    with pytest.raises(ValueError, match="configuration"):
        support.read_loaded_support(ex, parts)
    components[0].ReferencedConfiguration = "Test"
    components[2].Transform2.ArrayData[12] = 2
    with pytest.raises(ValueError, match="scaled"):
        support.read_loaded_support(ex, parts)
    components.pop()
    with pytest.raises(ValueError, match="six"):
        support.read_loaded_support(ex, parts)


def _circle(x, y, z, r):
    return [x / 1000, y / 1000, z / 1000, 0, 0, 1, r / 1000]


def _wall(x, y, r, length):
    return dict(cylinder=_circle(x, y, -5, r), area=2 * math.pi * r * length,
                edges=[_circle(x, y, z, r) for z in (length, 0)])


def _plate(label, t, radius=4.5):
    sites = list(product((-40, 40), (-20, 20)))
    flat = 120 * 80 - 4 * math.pi * radius**2
    faces = [dict(plane=[0, 0, -1, .004, 0., z / 1000], area=flat,
                  edges=[_circle(x, y, z, radius) for x, y in sites]) for z in (0, t)]
    for side in (-1, 1):
        faces.extend([dict(plane=[1, 0, 0, side * .060, 0, 0], area=80 * t, edges=[]),
                      dict(plane=[0, -1, 0, 0, side * .040, 0], area=120 * t, edges=[])])
    faces.extend(_wall(x, y, radius, t) for x, y in sites)
    return dict(file=f"D:/parts/{label}.SLDPRT", hash=label * 64, volume_mm3=t * flat,
                area_mm2=sum(f["area"] for f in faces), faces=faces, bounds_mm=[-60, -40, 0, 60, 40, t])


def _spacer():
    flat = math.pi * (11**2 - 5**2)
    faces = [dict(plane=[0, 0, 1, 0, .011, z / 1000], area=flat,
                  edges=[_circle(0, 0, z, r) for r in (5, 11)]) for z in (0, 46)]
    faces.extend(_wall(0, 0, r, 46) for r in (5, 11))
    return dict(file="D:/parts/c.SLDPRT", hash="c" * 64, volume_mm3=flat * 46,
                area_mm2=sum(f["area"] for f in faces), faces=faces, bounds_mm=[-11, -11, 0, 11, 11, 46])


def _instance(name, label, x, y, z):
    return dict(instance=name, loaded=f"d:\\PARTS\\{label}.sldprt", configuration="默认",
                suppressed=False, suppression=2,
                arm_from_part_mm=[[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z], [0, 0, 0, 1]])


def _inputs():
    rows = [_instance("low", "a", 0, 0, 0), _instance("high", "b", 0, 0, 60)]
    rows.extend(_instance(f"post{i}", "c", x, y, 14)
                for i, (x, y) in enumerate(product((-40, 40), (-20, 20))))
    return dict(width_mm=120, depth_mm=80, bottom_mm=14, top_mm=10, height_mm=70, pitch_x_mm=80,
                pitch_y_mm=40, bottom_hole_mm=9, top_hole_mm=9, outer_mm=22, bore_mm=10, bottom=_plate("a", 14),
                top=_plate("b", 10), spacer=_spacer(), occurrences=rows)


def _reject(data):
    result = check_support_measurements(**data)
    assert not result["passed"] and result["issues"] and not result["production_release"]
    return result["issues"][0]


def test_assembly_matches_by_loaded_path_and_geometry_not_order_or_title():
    data = _inputs()
    data["occurrences"].reverse()
    data["spacer"]["faces"].reverse()
    data["top"]["faces"].reverse()
    before = deepcopy(data)
    result = check_support_measurements(**data)
    assert data == before
    assert result["passed"] and not result["issues"] and not result["production_release"]
    assert result["height_mm"] == 70 and len(result["sites"]) == 4
    assert len(result["spacings"]) == 6
    assert min(p["spacer_mm"] for p in result["spacings"]) == 40
    for row in result["sites"]:
        assert row["bottom_gap_mm"] == row["top_gap_mm"] == row["axis_error_mm"] == 0


@pytest.mark.parametrize("field", ["width_mm", "depth_mm", "bottom_mm", "top_mm", "height_mm",
                                   "pitch_x_mm", "pitch_y_mm", "bottom_hole_mm", "top_hole_mm", "outer_mm", "bore_mm"])
def test_changed_design_without_updated_measurements(field):
    data = _inputs()
    data[field] += .05
    _reject(data)


@pytest.mark.parametrize("path,value", [
    (("occurrences", 3, "loaded"), r"D:\other\c.SLDPRT"),
    (("occurrences", 1, "loaded"), r"D:\parts\a.SLDPRT"),
    (("occurrences", 3, "configuration"), "alt"),
    (("occurrences", 3, "instance"), "POST0"),
    (("occurrences", 3, "suppressed"), True),
    (("occurrences", 3, "suppression"), 0),
    (("occurrences", 4, "arm_from_part_mm", 0, 0), -1),
    (("occurrences", 4, "arm_from_part_mm", 3, 1), 2.),
    (("occurrences", 4, "arm_from_part_mm", 2, 3), True),
    (("occurrences", 4, "arm_from_part_mm", 0, 3), -40),
    (("occurrences", 0, "arm_from_part_mm", 0, 3), .2),
    (("occurrences", 1, "arm_from_part_mm", 2, 3), 59),
    (("bottom", "volume_mm3"), math.nan),
    (("bottom", "file"), "D:/parts/B.sldprt"),
    (("top", "hash"), " " * 64),
    (("top", "area_mm2"), 1.),
    (("top", "faces", 6, "cylinder", 3), 1.),
    (("top", "faces", 6, "cylinder", 6), .0046),
    (("bottom", "faces", 8, "edges", 0, 2), .012),
    (("bottom", "faces", 0, "edges", 2, 0), .043),
    (("bottom", "faces", 0, "plane", 5), .001),
    (("bottom", "faces", 3, "plane", 0), 1),
    (("bottom", "faces", 3, "area"), None),
    (("spacer", "faces", 0, "edges"), []),
    (("spacer", "faces", 2, "area"), 2.),
    (("spacer", "volume_mm3"), 0.),
    (("spacer", "bounds_mm", 5), 47.),
    (("spacer", "hash"), None),
    (("top_hole_mm",), True), (("pitch_x_mm",), math.inf),
    (("pitch_y_mm",), 20), (("width_mm",), 100), (("outer_mm",), 9),
])
def test_corrupt_missing_or_inconsistent_records(path, value):
    data = _inputs()
    obj = data
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    _reject(data)


def test_reject_extra_or_missing_posts_and_through_wall():
    data = _inputs()
    data["occurrences"].pop()
    _reject(data)
    data = _inputs()
    data["occurrences"].append(deepcopy(data["occurrences"][-1]))
    _reject(data)
    data = _inputs()
    data["top"]["faces"].pop()
    _reject(data)


def test_plate_openings_checked_separately():
    data = _inputs()
    data.update(top_hole_mm=12, top=_plate("b", 10, 6))
    assert check_support_measurements(**data)["passed"]
    data.update(bottom_hole_mm=12, top_hole_mm=9)
    _reject(data)
    data.update(bottom_hole_mm=9, top_hole_mm=22, top=_plate("b", 10, 11))
    assert "seat" in _reject(data)


def test_reject_conflicting_second_cylinder_readback():
    data = _inputs()
    rows = [dict(origin_mm=[0, 0, 60], axis=[0, 0, 1], radius_mm=r,
                 circular_rims=[dict(center_mm=[0, 0, z], axis=[0, 0, -1], radius_mm=r)
                                for z in (0, 46)]) for r in [11, 5]]
    data["spacer"]["cylinders"] = rows
    assert check_support_measurements(**data)["passed"]
    rows[0]["circular_rims"][0]["center_mm"][2] = 2
    assert "rim" in _reject(data)
    rows[0]["circular_rims"][0]["center_mm"][2] = 0
    rows[1]["origin_mm"][0] = .1
    assert "survey" in _reject(data)
    rows.pop()
    assert "count" in _reject(data)


def test_reject_missing_occurrence_or_surface_evidence():
    for field in ("instance", "configuration", "suppression", "suppressed", "loaded", "arm_from_part_mm"):
        data = _inputs()
        del data["occurrences"][0][field]
        _reject(data)
    data = _inputs()
    data["spacer"]["center_mm"] = [0, 0, 24]
    _reject(data)
    data = _inputs()
    del data["bottom"]["faces"][0]["edges"]
    _reject(data)


def test_actual_spacing_and_axial_gaps_not_just_independent_offsets():
    data = _inputs()
    positions = [row["arm_from_part_mm"] for row in data["occurrences"]]
    positions[2][0][3] -= .00008
    assert check_support_measurements(**data)["passed"]
    positions[4][0][3] += .00008
    assert "spacing" in _reject(data)
    data = _inputs()
    data["occurrences"][1]["arm_from_part_mm"][2][3] += .00008
    data["occurrences"][2]["arm_from_part_mm"][2][3] -= .00008
    assert "gap" in _reject(data)
    data = _inputs()
    data["occurrences"][0]["arm_from_part_mm"][0][3] += .00008
    data["occurrences"][1]["arm_from_part_mm"][0][3] -= .00008
    assert "axes" in _reject(data)
