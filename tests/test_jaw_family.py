"""Common-tool screening must retain pickup pose and placement allowances."""
import pytest
from pydantic import ValidationError

from cadmcp.ir import DrawingSpec
from cadmcp.jaw_fit import _trial_sheet
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def test_scale_uses_whole_assembly_and_keeps_bom_lane_clear():
    sheet = DrawingSpec(model="Trial", sheet="A2", sections="none", bom_table=True,
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")])
    small = [((-35, -15, -8), (40, 15, 8))]
    assert _trial_sheet(sheet, small).scale == 2
    for start in (-110, -630):
        assert _trial_sheet(sheet, small + [((start, -3, -3), (-30, 3, 3))]).scale == "auto"
    assert sheet.scale == "auto"
