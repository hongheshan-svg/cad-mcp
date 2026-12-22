import math
from pathlib import Path
from runpy import run_path

import pytest


pairs = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_symmetric_print.py"))["pairs"]


@pytest.mark.parametrize("angle", [0, math.pi / 2, 3 * math.pi / 2])
def test_symmetric_print_follows_the_baseline_not_the_text_stream(angle):
    def line(text, offset):
        return [(symbol, 100 + i * math.cos(angle) + offset * math.sin(angle),
                 120 - i * math.sin(angle) + offset * math.cos(angle), angle)
                for i, symbol in enumerate(text)]

    glyphs = line("26±0.05", 0)
    mark, = pairs(glyphs[:2] + line("9.4", 2) + glyphs[2:])
    assert (mark["nominal"], mark["limit"]) == (26, .05)


@pytest.mark.parametrize("text", ["±0.05", "26±", "26±0.0.5", "26±0"])
def test_unreadable_symmetric_print_retains_evidence(text):
    row, = pairs([(c, i, 0, 0) for i, c in enumerate(text)])
    assert row["unresolved"] and row["fragments"] == text.split("±")


def test_overprinted_sign_is_ambiguous():
    glyphs = [(c, i, 0, 0) for i, c in enumerate("4±0.01")]
    a, b = pairs(glyphs + [glyphs[1]])
    assert a["unresolved"] and b["unresolved"]
