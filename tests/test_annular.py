"""Offline geometric recognition from SI surface parameters and mm-based mass properties."""
import math
from copy import deepcopy

import pytest

from cadmcp.learn.annular import recognize_annular_solid


def _sleeve(length=8.6, split=(1, 1), *, merge_edges=False):
    # Oblique axis through a displaced centre, unrelated plane origins.
    axis = [1 / 3, -2 / 3, 2 / 3]
    back = [-v for v in axis]
    radial = [.02, .01, 0]

    def point(z):
        return [p + z / 1000 * v for p, v in zip([.1, -.3, .2], axis)]

    def circle(z, radius):
        return [*point(z), *(axis if z else back), radius / 1000]

    section = 51 * math.pi
    radii = [7., 10.]
    ends = []
    for z in (0, length):
        origin = [u + v for u, v in zip(point(z), radial)]
        circles = [circle(z, r) for r, n in zip(radii, split) for _ in range(1 if merge_edges else n)]
        ends.append(dict(plane=[*(axis if z else back), *origin], circles=circles, area_mm2=section))
    walls = []
    for r, n in zip(radii, split):
        for i in range(n):
            cylinder = [*point(30 * r + i), *(axis if i else back), r / 1000]
            walls.append(dict(cylinder=cylinder, area_mm2=2 * math.pi * r * length / n,
                              circles=[circle(length, r), circle(0, r)]))
    return dict(volume_mm3=section * length, area_mm2=2 * section + 34 * math.pi * length,
                faces=ends + walls)


@pytest.mark.parametrize("length", [8.6, 11.5, 23.875])
@pytest.mark.parametrize("split,merge", [((1, 1), False), ((2, 1), False), ((1, 2), False),
                                          ((2, 2), False), ((2, 2), True)])
def test_oblique_axis_and_half_cylinders(length, split, merge):
    body = _sleeve(length, split, merge_edges=merge)
    body["faces"].reverse()
    before = deepcopy(body)
    result = recognize_annular_solid(body)
    assert body == before
    assert result["ok"] and result["reasons"] == []
    assert result["outer_mm"] == pytest.approx(20)
    assert result["bore_mm"] == pytest.approx(14)
    assert result["length_mm"] == pytest.approx(length)
    assert result["volume_mm3"] == pytest.approx(math.pi * (10**2 - 7**2) * length)


def _reject(body):
    out = recognize_annular_solid(body)
    assert out["ok"] is False and out["reasons"]
    assert set(out) == {"ok", "reasons"}


@pytest.mark.parametrize("key,value", [
    ("volume_mm3", 1377.92), ("area_mm2", 1239.06), ("volume_mm3", True),
    ("volume_mm3", math.inf), ("volume_mm3", "1377.90"), ("volume_mm3", 10**999),
    ("area_mm2", math.nan), ("faces", [None] * 4), ("faces", []),
])
def test_reject_incomplete_or_wrong_totals_even_with_a_plausible_box(key, value):
    body = _sleeve()
    body["bounds_mm"] = [-10, -10, 0, 10, 10, 8.6]
    body[key] = value
    _reject(body)


@pytest.mark.parametrize("path,value", [
    ((0, "plane", 3), .01), ((0, "plane", 1), math.nan), ((0, "plane"), [0] * 6),
    ((0, "area_mm2"), 161), ((2, "area_mm2"), 1), ((0, "circles"), []),
    ((0, "circles", 0, 6), .010), ((0, "circles", 0, 1), .05),
    ((1, "circles", 0, 3), 0), ((1, "circles", 0, 6), True),
    ((2, "cylinder", 0), .3), ((3, "cylinder", 6), .007), ((2, "cylinder", 6), -1),
    ((3, "cylinder", 6), math.inf), ((3, "cylinder", 6), 10),
    ((3, "circles", 1), None), ((3, "circles", 0, 6), .007),
    ((0, "cone"), [0.] * 8), ((0, "cylinder"), [0.] * 7),
])
def test_inconsistent_face_or_edge(path, value):
    body = _sleeve()
    obj = body["faces"]
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    _reject(body)


def test_reject_wrong_endpoint_and_parallel_but_offset_walls():
    body = _sleeve()
    face = body["faces"][2]
    face["circles"][1] = face["circles"][0]
    _reject(body)
    body = _sleeve()
    body["faces"][0]["circles"][1] = body["faces"][1]["circles"][1]
    _reject(body)
    body = _sleeve()
    body["faces"][3]["cylinder"][0] += .00002
    _reject(body)


def test_reject_altered_angle_even_with_unit_normal():
    for index, key, offset in ((1, "plane", 0), (2, "cylinder", 3)):
        body = _sleeve()
        body["faces"][index][key][offset:offset + 3] = [0, 0, 1]
        _reject(body)


def test_tiny_tilt_still_has_to_reach_the_far_rim():
    body = _sleeve(length=1500)
    assert recognize_annular_solid(body)["ok"]
    body["faces"][3]["cylinder"][3] += 1e-8
    _reject(body)


def test_reject_step_bevel_and_unequal_split_areas():
    body = _sleeve()
    body["faces"].append(dict(cone=[0.] * 8, area_mm2=2., circles=[]))
    _reject(body)
    body = _sleeve(split=(2, 1))
    body["faces"][3]["cylinder"][6] = .008
    _reject(body)
    body = _sleeve(split=(2, 1))
    body["faces"][2]["area_mm2"] += 2
    body["faces"][3]["area_mm2"] -= 2
    _reject(body)


def test_reject_partial_rim_evidence():
    body = _sleeve(split=(2, 2))
    body["faces"][0]["circles"].pop()
    _reject(body)
    body["faces"][1]["circles"].pop()
    _reject(body)


def test_imported_sleeve_half_cylinder_measurements():
    # Imported face areas replace the generated ones: 26/7 x 19, both walls split in half.
    body = _sleeve(length=19, split=(2, 2))
    body.update(area_mm2=940.5 * math.pi, volume_mm3=2978.25 * math.pi)
    for end in body["faces"][:2]:
        end["area_mm2"] = 156.75 * math.pi
        for arc in end["circles"]:
            arc[6] = .0035 if arc[6] == .007 else .013
    for face in body["faces"][2:]:
        inner = face["cylinder"][6] == .007
        face["area_mm2"] = (66.5 if inner else 247) * math.pi
        face["cylinder"][6] = .0035 if inner else .013
        for arc in face["circles"]:
            arc[6] = face["cylinder"][6]
    result = recognize_annular_solid(body)
    assert result["ok"] and result["outer_mm"] == 26 and result["bore_mm"] == 7
    assert result["length_mm"] == pytest.approx(19)
    assert result["volume_mm3"] == pytest.approx(2978.25 * math.pi)


def _chamfered():
    # 34/22 x 19 with C0.8 on all four edges. Axis along Y.
    def circle(y, radius):
        return [0, y / 1000, 0, 0, 1, 0, radius / 1000]

    faces = []
    for sign in (-1, 1):
        y = 9.5 * sign
        faces.append(dict(plane=[0, sign, 0, 0, y / 1000, 0], area_mm2=math.pi * 123.2,
                          circles=[circle(y, 11.8), circle(y, 16.2)]))
        for radius, slope in [(11, 1), (17, -1)]:
            faces.append(dict(cone=[0, sign * .0087, 0, 0, -sign * slope, 0, radius / 1000, math.pi / 4],
                              area_mm2=math.pi * (2 * radius + .8 * slope) * .8 * math.sqrt(2),
                              circles=[circle(y, radius + .8 * slope), circle(8.7 * sign, radius)]))
    for r in (11, 17):
        faces.append(dict(cylinder=circle(0, r), area_mm2=2 * math.pi * r * 17.4,
                          circles=[circle(-8.7, r), circle(8.7, r)]))
    return dict(faces=faces, area_mm2=sum(f["area_mm2"] for f in faces), volume_mm3=math.pi * 3156.16)


def test_equal_chamfers_need_separate_confirmation():
    body = _chamfered()
    _reject(body)
    result = recognize_annular_solid(body, allow_equal_chamfers=True)
    assert result["ok"]
    assert result["outer_mm"] == 34 and result["bore_mm"] == 22
    assert result["length_mm"] == 19 and result["chamfer_mm"] == pytest.approx(0.8)
    body["faces"].pop(2)
    assert not recognize_annular_solid(body, allow_equal_chamfers=True)["ok"]


@pytest.mark.parametrize("path,value", [
    ((1, "area_mm2"), 70), ((1, "cone", 0), 1), ((1, "cone", 7), 1.047),
    ((2, "cone", 6), .019), ((2, "cone"), None), ((2, "circles", 0, 6), .0153),
    ((6, "circles", 0, 1), -.0077), ((5, "circles", 1, 1), .0077),
])
def test_reject_inconsistent_cones_and_rims(path, value):
    body = _chamfered()
    obj = body["faces"]
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value
    assert not recognize_annular_solid(body, allow_equal_chamfers=True)["ok"]


def test_sw_surface_measurements_survive_the_learning_record():
    from types import SimpleNamespace as Obj

    from cadmcp.adapters.solidworks.learn import annular_measurements
    from cadmcp.learn.records import from_native

    body = _chamfered()

    def wrap(raw):
        surface = Obj(IsPlane=lambda: "plane" in raw, IsCylinder=lambda: "cylinder" in raw,
                      IsCone=lambda: "cone" in raw, PlaneParams=raw.get("plane"),
                      CylinderParams=raw.get("cylinder"), ConeParams=raw.get("cone"))

        def edge(circle):
            return Obj(GetCurve=lambda: Obj(IsCircle=lambda: True, CircleParams=circle))

        return Obj(GetSurface=lambda: surface, GetArea=lambda: raw["area_mm2"] / 1e6,
                   GetEdges=lambda: [edge(x) for x in raw["circles"]])

    solid = Obj(GetFaceCount=lambda: len(body["faces"]),
                GetFaces=lambda: [wrap(f) for f in body["faces"]],
                GetMassProperties=lambda _: [0, 0, 0, body["volume_mm3"] / 1e9, body["area_mm2"] / 1e6])
    solids = [solid]
    part = Obj(GetBodies2=lambda kind, visible: [] if visible else solids)
    ex = Obj(model=part, _qi=lambda x, _: x, _k=lambda _, default: default)
    measured = annular_measurements(ex)
    rec = {"kind": "part", "properties": {}, "texts": []}
    from_native(rec, {"configuration": "Test"}, {}, {"annular_measurements": measured})
    shape = rec["annular_candidate"]
    assert shape["chamfer_mm"] == pytest.approx(.8) and not shape["production_release"]
    assert shape["configuration"] == "Test"
    assert "material" not in rec
    solids.append(solid)
    assert annular_measurements(ex) is None
    solids.pop()
    solid.GetFaceCount = lambda: 1000
    assert annular_measurements(ex) is None
