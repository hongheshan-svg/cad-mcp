"""Only remove a synthetic separator at a proven line break in the same BOM cell."""
from types import SimpleNamespace

import pytest

from cadmcp import pdf_delivery


@pytest.fixture
def read(monkeypatch):
    raster = SimpleNamespace(getextrema=lambda: (0, 255))
    monkeypatch.setattr(pdf_delivery, "_render_print_region", lambda *_: raster)
    return lambda native, runs: pdf_delivery._printed_cell_text(None, (0, 0, 50, 20), native, runs)


def test_bom_wrap_preserves_original_and_line_positions(read):
    start = "PART-_ABJ20-M8-1.25-L6-T3-"
    runs = [((2, 2, 16, 6), "DESC"), ((2, 9, 47, 13), start)]
    assert read(start + "DESC", runs) == {
        "status": "verified", "printed": start + " DESC",
        "line_wrap": {"text": start + "DESC", "breaks": [len(start)]},
    }


@pytest.mark.parametrize("second,fragment", [
    ((14, 9, 17, 13), "21"),  # same row
    ((14, 7, 17, 10), "21"),  # overlapping baselines
    ((2, 2, 16, 6), " 21"),  # explicit spaces
    ((2, 2, 16, 6), "2 1"),
    ((2, 2, 16, 6), "22"),
    ((2, 2, 16, 6), "2"),
    ((2, -1, 16, 6), "21"),  # outside cell
])
def test_bom_wrap_cannot_hide_source_mismatch(read, second, fragment):
    cell = read("S-21", [((2, 9, 12, 13), "S-"), (second, fragment)])
    assert "line_wrap" not in cell
    assert cell["status"] != "verified" or cell["printed"].split() != ["S-21"]


def test_native_word_separator_survives_wrap(read):
    cell = read("S- 21", [((2, 9, 12, 13), "S-"), ((2, 2, 16, 6), "21")])
    assert cell == {"status": "verified", "printed": "S- 21"}
