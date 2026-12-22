"""Check the signed placement and topology of a locally clipped through bore."""
from copy import deepcopy
import math

import pytest

from cadmcp.grooved_wall import verify_grooved_wall

# 虚构尺寸：孔半径、侧向半圆槽半径、两轴偏距、孔段长度（mm）。
BORE, GROOVE, OFFSET, WEB = 2.6, .45, 2.3, 5.5
END = math.acos((OFFSET-GROOVE)/BORE)  # 交线端点的方位角


def _depth(t):
    """交线在方位角 t 处进入孔段的深度：两圆柱方程联立。"""
    return math.sqrt(max(0., GROOVE**2 - (OFFSET-BORE*math.cos(t))**2))


def _integrate(f, n=2000):
    """中点法积分 [-END, END]；t = END·sin(u) 消去端点处的根号奇异。"""
    return sum(f(END*math.sin(u))*END*math.cos(u)
               for u in (-math.pi/2+(i+.5)*math.pi/n for i in range(n)))*math.pi/n


def _slope(t):
    return -(OFFSET-BORE*math.cos(t))*BORE*math.sin(t)/_depth(t)


FULL_AREA = math.tau*BORE*WEB
AREA = FULL_AREA - _integrate(lambda t: BORE*_depth(t))
LENGTH = _integrate(lambda t: math.hypot(BORE, _slope(t)))


def _fixture(scale=1., oblique=False):
    # 解析公式生成的回读样式数据：交线取两圆柱的精确解，长度和面积独立积分。
    center = [7, -2, 8] if oblique else [0, 0, -18]

    def direction(x, y, z):
        return [.8*x-.6*y, .6*x+.8*y, z] if oblique else [x, y, z]

    def point(x, y, z):
        return [round(c+scale*v, 7) for c, v in zip(center, direction(x, y, z))]

    def cylinder():
        return dict(kind="cylinder", axis=direction(0, -1, 0), point_mm=point(0, -9, 0),
                    radius_mm=BORE*scale, internal=True)

    def ring(height, closed, start, sweep):
        pts = [point(BORE*math.cos(start+sweep*i/32), height, BORE*math.sin(start+sweep*i/32))
               for i in range(33)]
        return dict(kind="circle", length_mm=round(scale*BORE*sweep, 7), points_mm=pts, closed=closed,
                    neighbors=[cylinder(), dict(kind="plane", normal=direction(0, 1 if closed else -1, 0))])

    curve = []
    for i in range(33):
        theta = END*math.cos(math.pi*i/32)
        curve.append(point(BORE*math.cos(theta), _depth(theta), BORE*math.sin(theta)))
    common = dict(kind="curve", length_mm=round(LENGTH*scale, 7), points_mm=curve,
                  closed=False, neighbors=[dict(kind="cylinder", axis=[0, 0, -1], point_mm=point(OFFSET, 0, 35),
                                                radius_mm=GROOVE*scale, internal=True), cylinder()])
    rims = [dict(center_mm=point(0, h, 0), axis=direction(0, sign, 0), radius_mm=BORE*scale)
            for h, sign in [(WEB, -1), (0, 1)]]
    wall = dict(axis=direction(0, 1, 0), radius_mm=BORE*scale, circular_rims=rims,
                area_mm2=AREA*scale**2,
                boundary=[ring(WEB, True, .91, math.tau), ring(0, False, END, math.tau-2*END), common])
    return wall, dict(center=center, inward=direction(0, -1, 0), offset=direction(OFFSET*scale, 0, 0),
                      radius=GROOVE*scale, bore_radius=BORE*scale, web=WEB*scale)


@pytest.mark.parametrize("scale,oblique", [(1, False), (2.3, True)])
@pytest.mark.parametrize("area", [AREA-.0043, AREA, AREA+.0061])
def test_ideal_and_observed_area_with_verified_geometry(scale, oblique, area):
    wall, spec = _fixture(scale, oblique)
    wall["area_mm2"] = area*scale**2
    original = deepcopy(wall)
    assert verify_grooved_wall(wall, **spec) is None
    assert wall == original
    wall["boundary"].reverse()
    for edge in wall["boundary"]:
        edge["points_mm"].reverse()
        edge["neighbors"].reverse()
    assert verify_grooved_wall(wall, **spec) is None


@pytest.mark.parametrize("field,value", [
    ("offset", [-OFFSET, 0, 0]), ("offset", [OFFSET, .01, 0]), ("offset", [0, 0, OFFSET]),
    ("offset", [OFFSET-.05, 0, 0]), ("offset", [BORE+.01, 0, 0]), ("offset", [0, 0, 0]),
    ("radius", GROOVE+.01), ("radius", True), ("radius", -GROOVE), ("radius", math.inf), ("bore_radius", BORE+.01),
    ("web", GROOVE), ("web", WEB+.01), ("inward", [0, 1, 0]), ("inward", [0, -.9, 0]),
    ("center", [0, 0, -36]), ("center", [0, 0, float("nan")]),
])
def test_spec_rejects_mirrored_and_unrelated_grooves(field, value):
    wall, spec = _fixture()
    spec[field] = value
    assert verify_grooved_wall(wall, **spec)


@pytest.mark.parametrize("index", range(3))
@pytest.mark.parametrize("fault", ["missing", "duplicate", "extra_cut", "closed", "line", "length", "swapped",
                                   "missing_point", "wrong_point", "missing_owner", "extra_face", "wrong_axis"])
def test_each_edge_required_once_and_checked_over_its_span(index, fault):
    wall, spec = _fixture()
    edges = wall["boundary"]
    edge = edges[index]
    points = edge["points_mm"]
    if fault == "missing":
        del edges[index]
    elif fault == "duplicate":
        edges[(index+1)%3] = deepcopy(edge)
    elif fault == "extra_cut":
        edges.append(deepcopy(edge))
    elif fault == "closed":
        edge["closed"] = not edge["closed"]
    elif fault == "line":
        edge["kind"] = "line"
    elif fault == "length":
        edge["length_mm"] += .001
    elif fault == "swapped":
        points[7], points[8] = points[8], points[7]
    elif fault == "missing_point":
        del points[3]
    elif fault == "wrong_point":
        points[14][1] += .02
    elif fault == "missing_owner":
        edge["neighbors"].pop()
    elif fault == "extra_face":
        edge["neighbors"].append(deepcopy(edge["neighbors"][0]))
    else:
        edge["neighbors"][int(index == 2)]["point_mm"][2] += .01
    assert verify_grooved_wall(wall, **spec)


@pytest.mark.parametrize("field,value", [
    ("radius_mm", GROOVE+.001), ("point_mm", [-OFFSET, 0, 0]), ("axis", [.6, 0, .8]), ("internal", False),
    ("internal", 1), ("kind", "plane"), ("point_mm", [OFFSET, float("nan"), 0]),
])
def test_shared_edge_requires_an_internal_cylinder_on_the_declared_side(field, value):
    wall, spec = _fixture()
    wall["boundary"][2]["neighbors"][0][field] = value
    assert verify_grooved_wall(wall, **spec)


@pytest.mark.parametrize("i", [0, 1])
def test_both_plane_normals_and_circle_centers_matter(i):
    wall, spec = _fixture()
    normal = wall["boundary"][i]["neighbors"][1]["normal"]
    normal[1] *= -1
    assert verify_grooved_wall(wall, **spec) == "plane_neighbor"
    normal[1] *= -1
    wall["circular_rims"][i]["center_mm"][0] += .01
    assert verify_grooved_wall(wall, **spec) == "rims"


@pytest.mark.parametrize("field,value", [
    ("area_mm2", FULL_AREA), ("area_mm2", AREA-.5), ("area_mm2", math.nan),
    ("axis", [0, 0, 1]), ("boundary", None), ("boundary", []), ("circular_rims", None),
])
def test_partial_or_contradictory_evidence_never_passes(field, value):
    wall, spec = _fixture()
    wall[field] = value
    assert verify_grooved_wall(wall, **spec)


def _uneven_intersection():
    """与 CAD 曲线参数采样同样不均匀的交线点：既非等角也非等弧长，相对孔心。"""
    points = []
    for i in range(33):
        s = 1 - i/16
        t = END*(s + .12*math.sin(math.pi*s))
        points.append([round(v, 7) for v in (BORE*math.cos(t), _depth(t), BORE*math.sin(t))])
    return points


@pytest.mark.parametrize("z,area", [(-18, AREA+2e-10), (0, AREA), (18, AREA-2e-10), (-36, AREA+.0061)])
def test_four_positions_with_uneven_curve_sampling(z, area):
    wall, spec = _fixture()
    spec["center"][2] = z
    wall["area_mm2"] = area
    wall["axis"][1] = 1 if z == -36 else -1
    for rim in wall["circular_rims"]:
        rim["center_mm"][2] = z
    for edge in wall["boundary"]:
        for neighbor in edge["neighbors"]:
            if neighbor.get("radius_mm") == BORE:
                neighbor["point_mm"] = [0, 11 if z == -36 else -6.25, z]
                neighbor["axis"] = wall["axis"]
        for point in edge["points_mm"]:
            point[2] += z+18
    curve = wall["boundary"][2]
    curve.update(points_mm=[[x, y, z+dz] for x, y, dz in _uneven_intersection()])
    assert verify_grooved_wall(wall, **spec) is None
    # Identical area, topology, lengths and endpoints, but a local extra notch.
    curve["points_mm"][16][1] += .05
    assert verify_grooved_wall(wall, **spec) == "intersection"


def test_disconnected_arc_and_small_complement_with_same_circle_and_endpoints():
    wall, spec = _fixture()
    arc = wall["boundary"][1]
    arc["points_mm"] = [[BORE*math.cos(t), 0, -18+BORE*math.sin(t)]
                        for t in (END*(1-i/16) for i in range(33))]
    assert verify_grooved_wall(wall, **spec) == "circle_sweep"
