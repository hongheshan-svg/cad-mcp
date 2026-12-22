"""Whole-solid sleeve recognition from STEP, independent of face numbering."""
from hashlib import sha256
import json
import math

import pytest

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.round_section import RoundSection, sample
from cadmcp.learn.round_sleeve import inspect_sleeve
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_change import _cut_shape
from cadmcp.learn.step_pair import _write_step
from cadmcp.stock_conflict import StockCheck


def tube(axis=(0, 0, 1), center=(0, 0, 0)):
    return _solid(_cut_shape(_cylinder(center, axis, 12, 0, 80), _cylinder(center, axis, 9, 0, 80)))


def inspect(shape):
    data = _write_step(shape)
    return inspect_sleeve(data, sha256(data).hexdigest(), 0)


def test_arbitrary_axis_and_world_coordinates():
    r = inspect(tube((-1, 2, -3), (10, 5, 7)))
    json.dumps(r, allow_nan=False)
    assert r["direction"] == pytest.approx([i/math.sqrt(14) for i in (1, -2, 3)])
    assert r["end_mm"] == pytest.approx((10, 5, 7))
    assert r["origin_mm"] == pytest.approx([x-80*v for x, v in zip(r["end_mm"], r["direction"])])
    assert (r["outer_mm"], r["inner_mm"], r["length_mm"], r["wall_mm"]) == pytest.approx((24, 18, 80, 3))
    assert r["volume_mm3"] == pytest.approx(80*63*math.pi)
    assert r["whole_length_verified"] and not r["stock_verified"] and not r["production_release"]
    assert r["difference"]["same_solid"] and r["difference"]["common_mm3"] == pytest.approx(r["volume_mm3"])


def test_split_cylinders_and_split_end_annuli():
    def half(sign):
        frame = gp_Ax2(gp_Pnt(5, -2, 3), gp_Dir(2, 0, 1), gp_Dir(0, sign, 0))
        return _cut_shape(*(BRepPrimAPI_MakeCylinder(frame, r, 80, math.pi).Shape() for r in (12, 9)))

    shape = BRepAlgoAPI_Fuse(half(1), half(-1)).Shape()
    r = inspect(shape)
    assert r["cylindrical_faces"] == 4 and r["planar_faces"] == 4
    assert r["difference"]["same_solid"]


def test_missing_material_not_seen_by_three_samples():
    notch = _box(10, 13, -1, 1, 23, 24)
    raw = _write_step(_cut_shape(tube(), notch))
    digest = sha256(raw).hexdigest()
    selection = RoundSection(step=dict(file="notch.step", sha256=digest), solid_index=0, face_index=0)
    q = StockCheck(title="Tube", requirements="straight", outer_mm=24, inner_mm=18, basis="test")
    assert sample(raw, selection, q)["all_sampled_match"]
    with pytest.raises(ValueError):
        inspect_sleeve(raw, digest, 0)


@pytest.mark.parametrize("kind", ["eccentric", "blind", "radial", "step", "bracket", "solid"])
def test_reject_nonuniform_or_closed_sections(kind):
    blank = _cylinder((0, 0, 0), (0, 0, 1), 12, 0, 80)
    if kind in ("eccentric", "blind"):
        tool = _cylinder((1 if kind == "eccentric" else 0, 0, 0), (0, 0, 1),
                         9, 1 if kind == "blind" else -1, 81)
        shape = _cut_shape(blank, tool)
    elif kind == "bracket":
        shape = BRepAlgoAPI_Fuse(tube(), _box(11, 16, -2, 2, 5, 10)).Shape()
    elif kind == "radial":
        shape = _cut_shape(tube(), _cylinder((0, 0, 20), (1, 0, 0), 1, 0, 14))
    elif kind == "step":
        shape = _cut_shape(tube(), _cylinder((0, 0, 0), (0, 0, 1), 10, -1, 5))
    else:
        shape = blank
    with pytest.raises(ValueError):
        inspect(shape)


def test_digest_and_index_select_exact_occurrence():
    _, data = _roundtrip(dict(block=_box(30, 40, 0, 10, 0, 10), sleeve=tube()))
    digest = sha256(data).hexdigest()
    r = inspect_sleeve(data, digest, 1)
    assert r["step_sha256"] == digest and r["solid_index"] == 1
    for index in (0, 2, -1, True, .5):
        with pytest.raises(ValueError):
            inspect_sleeve(data, digest, index)
    with pytest.raises(ValueError, match="content"):
        inspect_sleeve(data+b" ", digest, 1)
