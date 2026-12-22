import hashlib

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.floating_head import FloatingHead
from cadmcp.learn.floating_head import witness


def gauge(travel, **values):
    args = dict(stem_max_mm=9.6, bore_min_mm=10.2, head_od_max_mm=15., flats_max_mm=13.,
                pocket_min_mm=14., corner_r_max_mm=1.5, rotation_deg=2., basis="trial")
    raw, proof = witness(FloatingHead(**dict(args, **values)), travel)
    assert proof["sha256"] == hashlib.sha256(raw).hexdigest() and proof["readback"]
    assert set(proof["bounds_mm"]) == {"head", "pocket", "stem", "bore"}
    return proof["checks"]


def test_offset_and_turn_check_separate_reopened_gauges():
    valid = gauge(.23)
    assert valid["stem"]["measured_mm"] == pytest.approx(.07)
    assert valid["head"]["measured_mm"] == pytest.approx(valid["head"]["analytic_mm"])
    bore = gauge(.23, bore_min_mm=10.)
    assert bore["stem"]["overlap_mm3"] > 0 and bore["head"]["overlap_mm3"] == 0
    turn = gauge(.23, rotation_deg=9.)
    assert turn["head"]["overlap_mm3"] > 0 and turn["stem"]["overlap_mm3"] == 0


@pytest.mark.parametrize("r", [0., 5., 7.])
def test_corner_and_sharp_pocket(r):
    checks = gauge(.11, corner_r_max_mm=r)
    h = checks["head"]
    if h["analytic_mm"] < 0:
        assert h["overlap_mm3"] > 0
    else:
        assert h["measured_mm"] == pytest.approx(h["analytic_mm"])
