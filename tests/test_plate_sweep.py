import math

import pytest

from cadmcp.calc import run
from cadmcp.errors import CadError


def sweep(offsets=(0,), transverse=0, pitch=14, **kwargs):
    slots = [dict(width_mm=9, center_distance_mm=pitch, rod_diameter_mm=8,
                  axial_offset_mm=a, transverse_offset_mm=transverse) for a in offsets]
    request = dict(lower_mm=-7.5, upper_mm=7.5, engagement_mm=22, reserve_mm=0)
    request.update(kwargs)
    return run("slot_travel", dict(slots=slots, plate_sweep=request))["result"]["plate_sweep"]


def _outside_mm3(r=4, R=4.5, d=.66, depth=22):
    """杆圆（r）落在槽端圆（R）外的面积 × 啮合长，两圆心距 d。"""
    lens = (r*r*math.acos((d*d+r*r-R*R)/(2*d*r)) + R*R*math.acos((d*d+R*R-r*r)/(2*d*R))
            - .5*math.sqrt((r+R-d)*(d+r-R)*(d-r+R)*(d+r+R)))
    return (math.pi*r*r-lens)*depth


OVERRUN_MM3 = _outside_mm3()


def test_four_rod_lower_overrun_and_corrected_replay():
    result = sweep([.073618254] * 4, lower_mm=-7.586381746)
    assert result["plate_interval_mm"] == [-7.426381746, 7.573618254]
    assert not result["covers_requested_range"]
    for row in result["slots"]:
        assert row["endpoint_overlap_mm3"] == pytest.approx([OVERRUN_MM3, 0], abs=1e-9)
        assert row["extend_positive_end_mm"] == .16
        assert row["extend_negative_end_mm"] == 0
        assert row["midpoint_shift_mm"] == .08
        assert row["revised_center_distance_mm"] == 14.16
    replay = sweep([-.006381746] * 4, pitch=14.16, lower_mm=-7.586381746)
    assert replay["covers_requested_range"]
    assert all(row["endpoint_overlap_mm3"] == [0, 0] for row in replay["slots"])


def test_reserve_is_not_interference():
    result = sweep(transverse=.24, reserve_mm=.1, lower_mm=-7, upper_mm=7.38)
    assert result["plate_interval_mm"] == [-7.32, 7.32]
    row, = result["slots"]
    assert row["endpoint_overlap_mm3"] == [0, 0]
    assert row["extend_negative_end_mm"] == .06
    assert row["midpoint_shift_mm"] == -.03


def test_offset_chord_and_full_disk():
    # 端圆心到杆心 = hypot(0.528, 0.396) = 0.66，与纯轴向超行程 0.16 的重叠相同
    row, = sweep(transverse=.396, lower_mm=-7.528, upper_mm=17)["slots"]
    assert row["endpoint_overlap_mm3"] == pytest.approx([OVERRUN_MM3, math.pi * 16 * 22])
    assert sweep([-8, 8])["plate_interval_mm"] is None


@pytest.mark.parametrize("kwargs", [dict(reserve_mm=-1), dict(lower_mm=8), dict(engagement_mm=0),
                                    dict(reserve_mm=.11, transverse=.4), dict(lower_mm=False),
                                    dict(upper_mm=math.nan), dict(unknown=1)])
def test_invalid_sweep(kwargs):
    with pytest.raises(CadError):
        sweep(**kwargs)
