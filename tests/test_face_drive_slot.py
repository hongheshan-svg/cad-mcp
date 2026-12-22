"""Independent slot orientation and useful reach on both sides of the pilot."""
import json
import math

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.face_drive_slot import measure_face_slot
from cadmcp.learn.port_body import _cut, _turned
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _mounted, _read, _write_step

pytest.importorskip("OCP")
from cadmcp.learn.step_access import _cylinder


def stock():
    blank = _turned((0., 0., 0.), (1., 0., 0.), [(0, 9), (11.5, 9), (12, 8.5)])
    return _cut(blank, _cylinder((0., 0., 0.), (1., 0., 0.), 3.4, -1., 13.))


def slotted():
    return _cut(stock(), _box(9, 14, -12, 12, -1.5, 1.5))


@pytest.mark.parametrize("angle", [0., 90., 180., -31.25, 355.1, 78.56])
def test_world_angle_and_full_width_chamfer_limited_driver(angle):
    tr = matmul(translate(-76, 25.3, 11.7), rotate_xyz(angle, 0., 0.))
    nut = _mounted(_read(_write_step(slotted())), tr[:3], copy=False)
    result = measure_face_slot(nut, [25.3, 11.7])
    json.dumps(result, allow_nan=False)
    assert result["angle_deg"] == pytest.approx(angle % 180.)
    assert result["width_mm"] == pytest.approx(3.) and result["depth_mm"] == pytest.approx(3.)
    assert result["end_x_mm"] == pytest.approx(-64.) and result["floor_x_mm"] == pytest.approx(-67.)
    assert result["usable_radius_mm"] == pytest.approx([3.4, math.sqrt(8.5**2-1.5**2)])
    assert [arm["sign"] for arm in result["arms"]] == [-1, 1]
    for arm in result["arms"]:
        assert arm["floor_radius_mm"] == pytest.approx([3.4, math.sqrt(9.**2-1.5**2)])
        assert arm["radius_mm"] == pytest.approx(result["usable_radius_mm"])


@pytest.mark.parametrize("defect", ["single", "wrong_end", "outer_bridge", "shifted", "tilted",
                                    "depth_mismatch", "width_mismatch", "floor_hole", "wall_relief"])
def test_rejects_incomplete_or_nonmatching_slot_halves(defect):
    part = stock()
    if defect == "single":
        part = _cut(part, _box(9, 14, -12, 0, -1.5, 1.5))
    elif defect == "wrong_end":
        part = _cut(part, _box(-2, 3, -12, 12, -1.5, 1.5))
    elif defect == "outer_bridge":
        part = _cut(part, _box(9, 14, -8, 8, -1.5, 1.5))
    elif defect == "shifted":
        part = _cut(part, _box(9, 14, -12, 12, -1.4, 1.6))
    elif defect == "tilted":
        part = _mounted(slotted(), rotate_xyz(0., .5, 0.)[:3])
    elif defect in ("depth_mismatch", "width_mismatch"):
        part = _cut(part, _box(9, 14, -12, 0, -1.5, 1.5))
        depth, half = (8.9, 1.5) if defect == "depth_mismatch" else (9., 1.55)
        part = _cut(part, _box(depth, 14, 0, 12, -half, half))
    elif defect == "floor_hole":
        part = _cut(slotted(), _cylinder((0., 6., 0.), (1., 0., 0.), .1, 8.5, 10.))
    elif defect == "wall_relief":
        part = _cut(slotted(), _box(10., 11., 6., 7., 1., 1.8))
    with pytest.raises(ValueError):
        measure_face_slot(part, (0., 0.))


@pytest.mark.parametrize("axis,pilot", [([0., .01], 6.8), ([.1, 0.], 6.8), ([0., 0.], 6.7),
                                       ([0., 0.], 0.), ([math.nan, 0.], 6.8)])
def test_registration_mismatch(axis, pilot):
    with pytest.raises(ValueError):
        measure_face_slot(slotted(), axis, pilot)
