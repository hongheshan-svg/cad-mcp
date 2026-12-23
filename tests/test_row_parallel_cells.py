from copy import deepcopy

import pytest



def _exit(y, ms, issues):
    return dict(park_offset_y_mm=y, issues=issues,
                cycle=dict(pitch_required_ms=ms, handler_ms=ms, nest_ms=4300))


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
