from copy import deepcopy

import pytest

from cadmcp.handoff_trial import ParallelCells
from cadmcp.parallel_cells import _common_routes, _common_stops, _layout


def _exit(y, ms, issues):
    return dict(park_offset_y_mm=y, issues=issues,
                cycle=dict(pitch_required_ms=ms, handler_ms=ms, nest_ms=4300))


def test_same_signed_park_and_ceil_across_whole_route():
    stations = [dict(candidates=[_exit(-120, 750, []), _exit(220, 2300, ["receiver_handler"])]),
                dict(candidates=[_exit(135, 700, []), _exit(220, 2440, ["receiver_nest"])])]
    option, = _common_routes(stations, 1300, 160)
    assert option["minimum_cells"] == 2 and option["park_offset_y_mm"] == 220
    assert option["per_station_ms"] == [2300, 2440]
    assert _common_routes(stations, 1300, 161)[0]["minimum_cells"] == 3
    for reason in ("receiver_stroke", "receiver_horizontal_budget", "stop_slide", "withdraw"):
        changed = deepcopy(stations)
        changed[1]["candidates"][1]["issues"].append(reason)
        assert not _common_routes(changed, 1300, 160)
    assert not _common_routes([*stations, dict(candidates=[])], 1300, 160)


def test_common_stop_is_a_proposal_until_every_station_replays_it():
    stations = [dict(candidates=[_exit(340, 7354, []), _exit(355, 7410, []), _exit(-265, 6920, [])]),
                dict(candidates=[_exit(225, 6815, []), _exit(355, 7410, []), _exit(-360, 7410, []),
                                 _exit(210, 0, ["insufficient_exit"])])]
    assert list(_common_stops(stations)) == [340, -360]
    assert [v["park_offset_y_mm"] for v in _common_routes(stations, 3900, 270)] == [355]
    stations[1]["candidates"].append(_exit(340, 7354, ["withdraw"]))
    assert _common_routes(stations, 3900, 270)[0]["park_offset_y_mm"] == 355
    stations[1]["candidates"][-1]["issues"] = []
    assert _common_routes(stations, 3900, 270)[0]["park_offset_y_mm"] == 340


def test_space_caps_and_flat_readback_limit():
    cfg = ParallelCells(basis="independent handling", resources="independent", max_cells=3,
                        reserve_ms=120, gap_mm=97, pitch_step_mm=20, envelope_mm=[430, 690, 360])
    limits = ([-84, -231, -151], [86, 447, 197])
    opt = _layout(cfg, limits, 2, 19)
    assert opt["pitch_x_mm"] == 280 and opt["required_xyz_mm"] == [450, 678, 348]
    assert opt["issues"] == ["envelope_x"]
    cfg.envelope_mm = (520, 640, 310)
    assert _layout(cfg, limits, 2, 19)["issues"] == ["envelope_y", "envelope_z"]
    cfg.envelope_mm = (1800, 720, 380)
    assert not _layout(cfg, limits, 2, 19)["issues"]
    assert _layout(cfg, limits, 2, 19, motion_gap_mm=140)["gap_mm"] >= 140
    assert _layout(cfg, limits, 4, 35)["issues"] == ["cell_limit", "instance_limit"]
    with pytest.raises(ValueError):
        _layout(cfg, ([0, 0, 0], [1, 1, 0]), 2, 19)


def test_clearance_screen_covers_whole_leg_including_reverse():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.handoff_sweep import closest_index

    head = dict(jaw=BRepPrimAPI_MakeBox(1., 1., 1.).Shape())
    solid = dict(work=BRepPrimAPI_MakeBox(gp_Pnt(7., 0., 0.), 1., 1., 1.).Shape())
    for leg in ((0, 10), (10, 0)):
        result = closest_index(head, solid, leg, .1, clearance_only=True)
        assert result["status"] == "gap_review"
    result = closest_index(head, solid, (0, 5), .1, clearance_only=True)
    assert result["status"] == "separated" and result["checks"] == 0 and not result["minimum_located"]
