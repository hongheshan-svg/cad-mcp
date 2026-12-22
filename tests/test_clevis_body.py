"""Synthetic metric clevis with a through slot and independent ear width."""
import hashlib
import json

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.clevis_body import export_clevis, make_clevis, verify_clevis
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _common, _mounted, _read, _volume, _write_step
from cadmcp.traverse_trial import _walls


PARAMS = dict(length_mm=84, width_mm=36, base_mm=16, corner_mm=3, web_mm=9,
              ear_width_mm=26, ear_thickness_mm=12, gap_mm=16, height_mm=40,
              tip_chamfer_mm=5, axle_z_mm=29, axle_bore_mm=12, pitch_mm=58,
              clearance_bore_mm=9, head_bore_mm=15, recess_mm=10)


@pytest.fixture(scope="module")
def sample():
    return export_clevis(**PARAMS)


def test_reopened_geometry_and_complete_cylinders(sample):
    raw, proof = sample
    json.dumps(proof, allow_nan=False)
    assert proof["passed"] and proof["same_solid"] and proof["readback"]
    assert proof["sha256"] == hashlib.sha256(raw).hexdigest()
    assert proof["solid_count"] == 1 and not proof["production_release"]
    for key in ("added", "removed"):
        assert proof["difference"][key]["count"] == 0
    shape = _read(raw)
    assert sorted(_walls(shape, 0)) == [(0, 29, 12, -20, -8), (0, 29, 12, 8, 20)]
    assert sorted(_walls(shape, 2)) == [(x, 0, d, a, b) for x in (-29, 29)
                                        for d, a, b in ((9, 0, 6), (15, 6, 16))]


def test_only_base_grows_and_slot_remains_open_to_both_sides(sample):
    old = _read(sample[0])
    params = dict(PARAMS, width_mm=44, length_mm=88)
    raw, proof = export_clevis(**params)
    wide = _read(raw)
    assert verify_clevis(raw, source_to_local=proof["source_to_local"], **params)["same_solid"]
    diff = _difference(old, wide)
    assert diff["removed"]["count"] == 0
    assert diff["added"]["volume_mm3"] == pytest.approx((88*44-84*36)*16 - 16*8*7)
    assert all(r["bounds_mm"][1][2] <= 16+1e-6 for r in diff["added"]["regions"])
    assert _common(wide, _box(-8, 8, -25, 25, 9, 40)) == 0
    assert _common(wide, _box(-8, 8, -25, 25, 0, 9)) == pytest.approx(16*44*9)


def test_registered_transform_and_same_volume_wrong_holes(sample):
    original = _read(sample[0])
    raw = _write_step(_mounted(original, translate(5, -3, 7)[:3]))
    placement = translate(-5, 3, -7)[:3]
    assert verify_clevis(raw, source_to_local=placement, **PARAMS)["passed"]
    for changes in (dict(pitch_mm=56), dict(axle_z_mm=27)):
        params = PARAMS | changes
        assert _volume(original) == pytest.approx(_volume(make_clevis(**params)))
        with pytest.raises(ValueError, match="differs"):
            verify_clevis(raw, source_to_local=placement, **params)
    with pytest.raises(ValueError, match="differs"):
        verify_clevis(raw, source_to_local=translate(-5, 3, -6.99), **PARAMS)
    with pytest.raises(ValueError, match="rigid"):
        verify_clevis(sample[0], source_to_local=[[-1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]], **PARAMS)


@pytest.mark.parametrize("change", [
    {"ear_width_mm": 37}, {"web_mm": 16}, {"tip_chamfer_mm": 14},
    {"ear_thickness_mm": 18}, {"pitch_mm": 70}, {"recess_mm": 16},
    {"corner_mm": 18}, {"axle_z_mm": 20}, {"axle_bore_mm": 22},
    {"axle_z_mm": 32, "tip_chamfer_mm": 12.8, "axle_bore_mm": 12},
    {"gap_mm": float("nan")}, {"height_mm": True},
])
def test_limits_reject_partial_bores_or_invalid_material(change):
    with pytest.raises(ValueError):
        make_clevis(**(PARAMS | change))
