"""Regression cases for feature clearances in the resolved part rules."""

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.rules import check_part


def _findings(rule, **spec):
    part = PartSpec.model_validate(dict(name="Test", part_no="T", title="Test", surface_treatment="无", **spec))
    return [row for row in check_part(resolve_part(part)) if row["rule"] == rule]


@pytest.mark.parametrize("diameters,step,offset,margin", [
    ([20, 30], 0, 0.5, 1.5),  # The free start is closer than the right shoulder.
    ([30, 20], 1, 1.5, 1.5),  # The free end is closer than the left shoulder.
    ([30, 20, 30], 1, 1, 1),  # Two shoulders, one finding per keyway.
    ([20, 30], 0, 0, None),   # 2 mm to the shoulder is allowed.
    ([30, 20], 1, 2, None),
    ([20], 0, 1, None),       # Both ends free.
    ([20, 20, 20], 1, 1, None),  # Equal diameters have no physical shoulders.
])
def test_keyway_clearance_only_counts_shoulders(diameters, step, offset, margin):
    rows = _findings("S003", material="45#",
                     base=dict(type="shaft", steps=[dict(length=30, diameter=d) for d in diameters]),
                     features=[dict(feature="keyway", name="Key", step=step, length=28, offset=offset)])
    assert [row["target"] for row in rows] == (["Key"] if margin is not None else [])
    if margin is not None:
        assert f" {margin:g} mm" in rows[0]["message"]


@pytest.mark.parametrize("edge,direction,face,position,angle,warning", [
    ("front", "up", "top", [0, -28], 90, True),
    ("front", "up", "top", [0, -28], 0, False),
    ("front", "up", "top", [0, -27], 90, False),  # 6 mm = 2t + r
    ("back", "up", "bottom", [0, 28], -90, True),
    ("left", "up", "top", [-48, 0], 0, True),
    ("right", "up", "top", [48, 0], 180, True),
    ("right", "up", "top", [48, 0], 90, False),
    ("front", "up", "front", [0, 14], 90, True),
    ("front", "up", "front", [0, 14], 0, False),
    ("left", "down", "left", [0, -12], 90, True),
    ("left", "down", "left", [0, -12], 0, False),
])
def test_slot_clearance_uses_nearest_end_at_each_bend(edge, direction, face, position, angle, warning):
    rows = _findings("R008", category="sheet_metal", material="SPCC",
                     base=dict(type="sheet_metal", profile=dict(shape="rect", width=120, height=80),
                               thickness=2, flanges=[dict(edge=edge, direction=direction, length=40)]),
                     features=[dict(feature="hole", name="Slot", face=face, type="slot", size=4,
                                    slot_length=10, slot_angle=angle, positions=[position])])
    assert [row["target"] for row in rows] == (["Slot[0]"] if warning else [])
    if warning:
        assert "5.00 mm" in rows[0]["message"]
