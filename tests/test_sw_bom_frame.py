import pytest

from cadmcp.adapters.solidworks.table_layout import _bom_right_limit


def test_bom_avoids_right_centre_mark_after_note_reflow():
    lines = [(579, 210, 594, 210), (25, 10, 584, 10), (584, 10, 584, 410)]
    frame = (25, 10, 584, 410)
    assert _bom_right_limit(lines, frame, (409, 163, 589, 222.4)) == pytest.approx(577.5)
    assert _bom_right_limit(lines, frame, (409, 147, 589, 206)) == 584
    assert _bom_right_limit(lines, frame, (409, 210, 589, 263)) == pytest.approx(577.5)


def test_bom_uses_most_inward_mark_and_ignores_full_width_lines():
    lines = [(580, 120, 584, 120), (577, 121, 594, 121), (25, 125, 584, 125),
             (561, 216, 594, 216), (490, 130, 510, 130)]
    assert _bom_right_limit(lines, (25, 10, 584, 410), (409, 100, 589, 150)) == 575.5
